---
title: Apple Client
---

# Apple client

The native Apple client under `clients/apple/` is a SwiftUI application for iOS
27+ and macOS 26+ (ADR-0211). It consumes only the versioned HTTP API. It does not import
the Python server, run an agent loop, or create a second source of truth.

## Build and connect

Open `clients/apple/Veetbot.xcodeproj` with a full Xcode installation and build
the `Veetbot` target for an iOS or macOS destination. The target has no
third-party dependencies. The companion Swift package supports command-line
compilation and transport/reducer tests:

```bash
scripts/run_apple_ui_macos_vm.sh make test-apple
scripts/run_apple_ui_macos_vm.sh make test-apple-ios-package
scripts/run_apple_ui_macos_vm.sh /bin/sh -c 'make test-apple-ui-macos && make test-apple-ui-ios'
```

Run them from the repository root; the script runs each command inside the
local Apple VM, so no test drives the desktop
([local test sandboxes](plan/development-toolchain.md#local-test-sandboxes)).
`make test-apple-ios-package` runs the four iOS-only Swift Testing suites on an
iPhone simulator. `make test-apple` requires full Xcode and guarantees that Swift Testing suites
execute; it fails instead of accepting the Command Line Tools behavior that can
compile the bundle without running it. `make test-apple-ui` also requires full
Xcode. It uses a debug-only hook to resize the real macOS SwiftUI window,
terminates the app, and verifies the relaunched window has the same size. It
also exercises the Mac Email mode and exact draft approval journey. It
then selects available iPhone and iPad simulators and launches a debug-only,
in-process fixture to verify that historical rows open and switch conversations,
new-conversation rows open the chat surface, and selected transcripts render.
Email journeys cover mode switching, feedback, editing, learning controls and
compact-trait navigation on both simulator families.
`make test-apple-ui` runs the Mac cases inside a local Tart macOS VM with
`make test-apple-ui-macos-vm`, so they never take over your desktop, then
runs `make test-apple-ui-ios`. Set the VM up once with
`tart clone ghcr.io/cirruslabs/macos-tahoe-xcode:27 veetbot-macos-ui`.
CircleCI runs `make test-apple` and the Mac cases in
the required `apple` job, and the simulator cases in the `apple-ios-iphone`
and `apple-ios-ipad` jobs at the same time, one device per executor and two
shards each (ADR-0230); the required `apple-ios` status passes once both have.

The connection screen accepts an HTTPS base URL and a static bearer token.
Plaintext HTTP, embedded URL credentials, queries, and fragments are rejected.
The base URL may be stored in preferences. The token is stored as a
device-local generic Keychain password and is never written to `UserDefaults`.
The app uses the local Data Protection Keychain under its team-signed
application identifier, with synchronization disabled. The tracked project
names the owner's development team in its project-level and UI-test build
settings; another developer selects their own team under the target's Signing &
Capabilities settings. A
macOS upgrade from the earlier file-based Keychain item is attempted without
displaying an authentication prompt; if its ad-hoc signature no longer has
access, the user must enter the token once in the signed build. The transport
keeps an already-unlocked token only in process memory for the current app
session, so ordinary API requests do not repeatedly reopen Keychain. It refuses
redirects, uses the operating system trust store, and maps `401` to
re-authentication while preserving `403` as an authorization failure.

Once a connection is configured, the application-delegate adaptor requests
notification authorization and registers with APNs. The client mints one
`client_device_id`, stores it in the nonsynchronizing Data Protection Keychain
beside the bearer credential, and posts the APNs token and build-derived sandbox
or production environment to `POST /v1/devices`. System registration runs again
on launch and Apple invokes the same upload path whenever it rotates the token.
Forget saved connection, under Data & privacy, stops chat at once, then
attempts to revoke that server device and to cancel any open browser sign-in
before it deletes the local bearer. The server address stays. It still deletes
the bearer if revocation fails, and reports the error. It also erases
remembered Kindle data and, on the Mac, removes the shared-folder grants. If a
login removal could not be confirmed, Settings says so.
A `404` from the feature-gated device surface marks notifications unavailable
without preventing the rest of the client from using an older server.

The tracked target selects platform-specific push entitlements: iOS declares
`aps-environment`, and macOS declares
`com.apple.developer.aps-environment`. Enabling the push capability for the
application identifier and regenerating provisioning profiles remain owner
actions in the Apple Developer portal. Debug and release simulator builds remain
unsigned-build compatible, and the debug UI-test fixture suppresses the
permission request.

Approval status uses the API's uppercase five-value wire vocabulary. A pending
approval remains actionable in its tool card with Approve once and Deny controls;
Deny takes an optional reason. When the server offers one approval for the rest
of the request, for the scripts Veetbot writes (ADR-0342) or for changes to one
saved job (ADR-0344), the card shows the server's summary of what that allows
and leads with Allow for this request, beside Approve once and Deny. A server
that makes no offer leaves Approve once and Deny.
A `browser.act` card instead names the action, the element and the page, marks
website text as such, and offers Allow once, Deny, and, when the server offers
it, Allow all actions for this task after a confirmation. The card displays the
server's site scope, limits and exceptions beside that choice. When the server
offers one approval for the request on that signed-in website (ADR-0302), the
card instead leads with Allow for this request beside Allow once and Deny, with
the server's words for what it covers beneath. An active task permission shows
above the composer with its remaining actions and time and a Stop control
(ADR-0129).

Settings are A2 pages, one per group: Connection, Models, Website access,
Integration keys, MCP servers, Notifications, Appearance, the Mac's Folder
access, iOS's SMS integration, and Data & privacy. On the
Mac and iPad a sidebar on deep paper lists the groups under "Settings", the
chosen row in the selected tint, with an amber count beside Connection while
the server rejects the token and beside Website access and MCP servers for
each row that needs the owner; the iPhone lists the groups with a
short value, or that count, beside each and pushes the chosen one. Each group is a card on
paper with hairline rows, fields in the `a2Field` well, the one primary action
as a filled capsule and the rest as
hairline or quiet capsules. Connection opens with its status (Connected or
Needs attention), the server with when the token last worked ("verified 2 min
ago", from the last authenticated session list) and the token ("Saved in
Keychain on this device."), and the token field has a show/hide control.
Website access groups its logins under Needs attention, Setting up and Ready,
and MCP servers under Needs attention and Ready, each with a count. Add
website, Add server and Add key open a sheet, and a row expands for its
details and actions; a row that needs the owner shows them at once.
Folder access (ADR-0406), on the Mac only, shares up to eight folders with
Veetbot. Choose folder… adds one with Read access, and the menu beside its
path sets Read, Write or Admin or removes access; an earlier selection shows
Write only until the owner changes it. Read lists the folder and sends file
contents to the chat, Write adds creating and replacing files, and Admin adds
creating folders, moving items and permanently deleting files or empty
folders, each with approval. A selection covers its subfolders, and the Mac
must stay open and connected. Retry device registration appears while the
server has not yet recorded the Mac's current folders. The server side is in
[Deployment](deployment.md#mac-folder-access).
Notifications says whether this device may show them (with Allow
notifications or Open System Settings), then lists the devices the server
notifies from `GET /v1/devices`, this one first, each with Send test (a
content-free test notification) and, for other devices, Remove after a
confirmation, which revokes it; both need `device.write`, and a server without
the routes says so; a surface of a provider this client does not know is still listed. Muting kinds per device has no update route and is not
offered. Appearance adds a System, Light or Dark theme, applied to every window.
Data & privacy adds Clear local cache, which asks first and then empties this
device's cached chat list and artifacts and reloads them from the server; chats
stay on the server. Website rows offer "Use for new chats". MCP servers
(ADR-0255) lists the servers from `GET /v1/mcp-servers`, operator rows marked
Built in, each with its status and access; adds one by name, HTTPS address and
access (Read-only, Direct messages, or Asks before each call) through `POST /v1/mcp-servers`,
or from a pasted configuration; signs in to it in the app through
`POST /v1/mcp-servers/{id}/sign-in` and an authentication session that returns
on the `veetbot://mcp-sign-in` callback; signs out; and removes it after a
confirmation. A Built in row that signs in, the Scale VP bridge (ADR-0384),
offers only Sign in, or Sign in again once it is ready: it shows a data-use notice, and Continue starts the
same sign-in with `data_use_confirmed`. A `superseded` outcome says that
another sign-in finished later and is the one in use. New chats use a server once it is ready. The group needs
`settings.read` and `settings.write`; a server without the routes says the
feature is not enabled. Integration keys (ADR-0275) lists each saved key by
label, origin and authentication scheme, never its value, with Copy reference,
Replace and Delete, and adds one with Add key, under the same two scopes; see
[Integration keys](integration-keys.md). A server without the routes says the
keys are not enabled.

First-run setup is Connect: step 1 is the Connection group under "Connect this
Mac (or iPhone, iPad) to your Veetbot." and a sentence on where the token is
kept. Once the server accepts the token, step 2 explains notifications and
asks Allow notifications or Not now (connecting raises no system prompt before
this choice; Not now leaves it to Settings), and step 3, "Ready.", summarises
the server, the token, notifications and websites before Open Chat. The Models card (ADR-0119) reads and saves
`/v1/settings/models` under `settings.read` and `settings.write`: a chat model
and reasoning effort, which apply to new chats and to the next message, and a
memory model and effort limited to the evaluated combinations the server
offers. A server without the resource hides the pickers. The Connect
or Update Connection action sits inside the Connection card, while the footer is
limited to closing the configured settings surface. Configured macOS clients
open settings in a separate window that resizes horizontally and vertically and
restores its last frame; first-run setup remains embedded in the resizable main
window. The main window has a separate persisted frame, so its last size and
position are restored without interfering with the settings window. Mac
sheets are resizable by default: each opens at its ideal size and can grow in
both directions unless it caps a dimension (`sheetFrame`). Appearance
preferences choose a text size and a system, rounded, serif, or monospaced face.
They are stored in device preferences and apply immediately. The face reaches
transcript body text and the composer only; panels and controls keep the system
face, and tool text stays monospaced. On Mac, text size scales every text role,
including both panels, by 0.9 (Compact), 1.12 (Comfortable), or 1.3 (Large).
System retains the design's base sizes. On iPhone and iPad, explicit sizes still
scale transcript body text only, and System preserves Dynamic Type. The face
defaults to System.

### Design tokens

The interface draws from one set of semantic colours in
`clients/apple/Veetbot/Views/AppTheme.swift`, the "A2 Dock" palette the owner
chose on MagicPath in October 2026. Each token carries a light value and a
night-green dark value and resolves with the view's appearance, so no screen
chooses a colour by mode. The tokens are:

| Token | Role | Light | Dark |
| --- | --- | --- | --- |
| `paper` | the page: transcript and reading surfaces | `#fcfaf6` | `#0c211d` |
| `paperDeep` | the sidebar and the mode bar | `#f3f0e8` | `#091a17` |
| `surface` | a card on the page | `#ffffff` | `#14302a` |
| `field` | a sunken input or segment | ink at 5 % | ink at 8 % |
| `ink`, `inkSoft`, `inkFaint` | text in three weights | `#102923`, `#2f4640`, `#566a64` | `#ece6d8`, `#bccbc5`, `#95a8a1` |
| `teal`, `tealFill`, `tealText`, `tealWash` | marks, filled buttons, links, the owner's capsule | `#0e8b78`, `#0b7a69`, `#086657`, teal at 10 % | `#36d5bb`, `#36d5bb`, `#5ee3c9`, teal at 12 % |
| `amber`, `amberText`, `amberLine`, `amberWash` | what needs the owner: a dot, a line of text, a card border, a wash | `#e0a23a`, `#7a4a0e`, `rgba(201,128,26,.55)`, `rgba(242,169,59,.12)` | `#f2a93b`, `#f2a93b`, `#f2a93b` at 50 %, `#f2a93b` at 10 % |
| `red` | failure | `#b4452e` | `#e07a62` |
| `hairline`, `hairlineStrong`, `selected` | dividers, borders, the chosen row | ink at 14 %, 28 %, 9 % | ink at 10 %, 22 %, 12 % |
| `toastBackground`, `toastText`, `toastAction` | a toast: ink ground, paper text, its Undo | `#102923`, `#fcfaf6`, `#5ee3c9` | `#ece6d8`, `#0c211d`, `#086657` |

Type follows design-system type revision 2 (`VeetType.swift`). A view names
one of seven roles with `.veetType(_:weight:)`, never a point size or a raw
text style, and only the 400, 500 and 600 weights exist; `VeetTypeTests` fails
on any view under `Views/` that sets a literal size, a raw text style or bold.

| Role | Use | Mac | iPad | iPhone |
| --- | --- | --- | --- | --- |
| `display` | conversation and page titles, serif | 24 | 26 (scales as Title) | Title |
| `title` | headings inside content and sheets, 600 | 17 | Title 3 | Title 3 |
| `body` | transcript prose and the composer | 15 | Body | Body |
| `ui` | sidebar rows, buttons, fields, segments | 13 | Subheadline | Body |
| `dense` | tables, header at 600 | 13 | Subheadline | Subheadline |
| `meta` | counts, times, tool lines, help text | 12 | Footnote | Footnote |
| `label` | section labels, 600 | 11 | Caption | Footnote |

The table gives Mac base sizes; explicit text-size choices scale them together,
preserving the hierarchy. Comfortable panel rows are 14.56 points, metadata
13.44, and section labels 12.32. The iPhone and iPad roles scale with Dynamic Type.
Mac People filter titles use medium-weight UI text in ink to keep the scaled
relationship label legible on standard-resolution displays.
`.veetMono()` sets the work ledger and code in SF Mono at the scaled Mac meta size, and
`.veetIcon(_:)` sizes symbols to the row icon (15, 18 or 20 points).
`.transcriptBody()` marks the transcript, where the body role follows the
owner's face and size. Gaps come from one scale, `VeetSpace` (4, 8, 12, 16, 24,
32, 48), and row, control and gutter sizes from `A2Metrics`.

Every sidebar row uses `SidebarRow`: a fixed icon column, the title in the ui
role, and a trailing slot in the meta role, so chats, folders, schedules,
History and Needs you titles start at one x. Section labels align with the icon
column; New folder is a + beside the Folders label, and New chat a teal compose
button beside the sidebar's search, which filters rows by title. A
conversation's move and delete actions replace the trailing slot on hover and
sit in its context menu, where nothing hovers. Copy and Select Text show on
hover on the Mac and iPad (a tap shows them on an iPad without a pointer); the
iPhone keeps them visible, since a long-press menu would take the gesture text
selection uses (ADR-0122). A conversation opens at its latest turn, and its
title reaches the toolbar only once the display title has scrolled away.

Capsule buttons come in three weights (filled teal, hairline, quiet) in
`A2Controls.swift`.

A field's example or hint is its placeholder, passed as `.a2Prompt(_:)`: verbatim
text in `inkFaint`, as the design system draws every placeholder. The platform's
own placeholder grey is nearly as strong as typed text in a plain field, and a
placeholder written as a localized key turns an example address into a blue
link. A field in a `Form` passes `.a2FormPrompt(_:)`, which leaves the Mac's
label beside the field alone. `FieldPromptTests` fails on any field under
`Views/` that passes neither.

A change the server has confirmed is announced with a toast
(`ToastCenter`, drawn by `A2Toast.swift`): one short sentence in an ink
capsule at the bottom centre of the window or sheet, read out by VoiceOver.
A confirmation leaves after 2.2 seconds. Where the server can reverse the
change, the toast offers Undo, stays six seconds, holds while the pointer or
keyboard focus rests on it, and on success says what was restored; Undo is
also a VoiceOver action on the toast. Only one toast shows at a time, in the
topmost window or sheet, and a newer one replaces it. A failure never toasts:
its error stays beside the control that failed. Toasts confirm memory review
and deletion, Email's Handled (with Undo, through the reversible attention
command), a merge or keep-separate answer to a possible duplicate, persona
saves, and accepted or declined persona suggestions.

Chat is the first surface drawn with these tokens: the sidebar on `paperDeep`
with a "Needs you" group ahead of Recent, folders and Scheduled; answers on bare
paper behind a small teal mark; the owner's messages in `tealWash` capsules; each
tool run on iPhone and iPad one sentence that opens into a monospaced ledger,
while Mac tool calls open in the right panel's Activity tab; a pending approval or
clarifying question docked above a translucent composer while the transcript
shows one amber "Waiting for your approval" line. On a compact window the chat
list slides over the conversation from the leading edge. On Mac, the transcript
and composer fill the center panel with 32-point side gutters, including when
the activity panel is hidden; they do not stop at a centered 680-point column.
iPhone, iPad and artifact reading widths retain their existing limits. Email follows (see
"Email mode" below), then Memory, People and Schedules (see "Memory and
People" below), and Persona, Settings and Connect complete the set: the
persona's entries as a card of hairline rows of fields, a server conflict and
each nomination from memory in an amber-edged card with Affirm as the filled
capsule and Decline as a quiet one. With a server that has them (ADR-0226),
Persona uses a section sidebar on Mac and regular-width iPad, and a section
menu on compact screens: Voice, What Veetbot assumes, Nominations and
Boundaries. Empty Nominations and Boundaries pages explain that no items are
available. UI navigation checks wait for foreground and hittable controls, then
anchor native menu touches to the app window and require the menu to close.
Model-picker journeys also wait for settled menu geometry and confirm dismissal
before asserting the exact server-saved choice and its later read-back.
Moving between sections preserves unsaved edits. A server without
tone support opens What Veetbot assumes instead of Voice. Voice contains
the Lean towards chips (Brief, Warm, Direct, Formal,
Playful; up to three, Formal and Playful replacing each other) and How that
sounds, an example reply the server generates from the unsaved voice and labels
"Example — generated, not saved" (or a labelled illustration of the chips when
it cannot); each entry under What Veetbot assumes has an on/off switch and says
when the memory it came from has changed; and Boundaries lists the active
rules the server reports, each enforced by a named policy rule or setting. `HairlineDivider`,
`FilterPillButtonStyle`, the `a2Field`, `a2List` and `a2Card` modifiers, and
the reading-page pieces `A2SectionHeading`, `A2KindLabel`, `A2RecordGroup`,
`A2Quote`, `A2EmptyState` and `A2SheetHeader` join the shared controls for the
surfaces that follow.

Website Access lists the authenticated principal's browser profiles and lets the
user choose one `READY` profile for new conversations. Adding access, or
signing in again to a profile that is not revoked, uses Sign in on this device
by default (ADR-0128). The private sign-in window places the instructions and
confirmation beside the website on Mac and regular-width iPad; compact screens
keep the explanation above the website and confirmation below it. On the Mac
the window is a resizable sheet that opens at 1000 by 760 points and shrinks
no smaller than 820 by 680. The app opens
a `WKWebView` with a non-persistent data store, the platform's own user agent,
no injected script or message handler, and top-level navigation confined to
the profile's origins. For a new website, a move to another address of the same
website is held back and named, and Allow adds that exact address to the new
login and continues there (ADR-0287). The user types usernames, passwords, and one-time codes
into the website itself, and the app reads none of them. When the user taps
I'm signed in, the app creates the profile if it is new, begins a device
ceremony, and sends that website's cookies and `localStorage` once, directly
to the isolated browser service's handoff address, with the ceremony's
single-use capability and never with the Veetbot API credential. It then
clears the window's data. No cookie, storage value, capability, or confirmed
page address is persisted, logged, or kept in view state. The service filters
and verifies the session and decides the outcome. Passkeys and identity
providers on other origins do not work in that window. The one exception to
keeping nothing is a saved Kindle login (ADR-0393): Remember on this device,
chosen before signing in, keeps that website's data in a separate WebKit store
in this app, even after Cancel, and Forget on this device, in the window or on
the login's row, clears it. Every profile row that
is not revoked has Sign in again once it is expanded, or at once when it needs
the owner. It signs in the way that login last began (ADR-0297): the device
window, or Veetbot's remote browser for a login last signed in there, whose
row then also offers Use this device. Use Veetbot's remote browser is also available there, before a sign-in
attempt and after a supported failure: it clears the window's data and continues
with the remote ceremony below. For a saved login, backing out of that ceremony
keeps the login, and a sign-in started from a chat opens Website Access for its
link (ADR-0288). A Task approvals group at the end of Website Access holds the
Task approval websites disclosure, which lists the website addresses that may
offer a task permission, kept on the server for
every device (`/v1/browser-task-scopes`): Add website asks for confirmation,
up to sixteen addresses, and removing one ends its active task permissions.
While any task permission is active (ADR-0129), a compact Task permissions row
beneath it shows how many, and its menu stops any one of them at once.

Use Veetbot's remote browser remains the alternative. It sends the exact
public-HTTPS primary origin, optional `additionalOrigins` included in
`allowedOrigins`, and the login-page URL to Veetbot. Each additional value
must also be an exact public HTTPS origin. The client then presents a
separate Continue in web browser action for the server's five-minute,
single-use browser ceremony. A rejected system-browser handoff cancels the
ceremony and removes its unused profile; a ceremony-creation failure also
rolls its partial profile back. In that mode the user enters usernames,
passwords, passkeys, and MFA directly in the isolated browser surface; the
app has no website-credential fields and receives no keystrokes, cookies,
storage state, or provider material. It reads only the secret-free ceremony
status, when the user asks and whenever the app becomes active or Website
Access appears.
The direct surface gives numbered focused-field instructions and identifies a
closed, reloaded, incomplete, or expired one-time link. The app exposes Start
over to remove that setup and obtain a fresh ceremony.
The selected opaque profile UUID is a device preference, is cleared when the
server connection changes or credentials are forgotten, and is included only
when the client creates a new session. The server revalidates ownership and
readiness before persisting that binding.

Data & privacy displays the installed marketing version and build number. The
first build with recoverable Website Access is version 0.1.1 (2), so an older
installed binary can be identified without comparing source revisions.

## TestFlight delivery

The `apple-testflight` CircleCI job archives the generic macOS destination from
each tested `main` revision after the production API deploy succeeds. It uses
CircleCI's project-scoped pipeline number as the build number without editing
the tracked Xcode project, verifies the archived build number, bundle identifier,
and code signature, and uploads directly to App Store Connect. The installer package is built
from that archive with `productbuild`, with no `xcodebuild -exportArchive`
step, so Apple receives the value the job inspected. The signed archive is not retained as a CircleCI artifact.

The job installs the CircleCI-managed `veetbot-app-store` application-signing
bundle, imports the installer identity from the restricted
`veetbot-apple-signing` context into a job-owned temporary keychain, and uses
the separate restricted `veetbot-apple-testflight` context for App Store
Connect authentication. The setup procedure and exact context variables are in the
[production deployment guide](deployment.md#macos-testflight-delivery).
The first pipeline number used this way must be greater than the latest macOS
build already accepted by App Store Connect.

App Store Connect must assign accepted builds to the intended TestFlight group,
with automatic distribution enabled if every build should become available
without operator action. Each Mac must install Veetbot through TestFlight and
enable automatic updates there. Upload success means Xcode handed the build to
Apple successfully; later processing, group assignment, and installation remain
external states visible in App Store Connect and TestFlight.

## Runtime behavior

One submitted message creates one run, unless it is a follow-up to a run that
is already working (below). A stable idempotency key is reused across
connection retries. While a deploy restarts the API, the proxy in front of it
answers with its own 502, 503 or 504 page. The session list, pending approvals,
browser task grants and notification sync use the same restart window as a
follow-up's session read and keyed submission. They retry those proxy responses
for up to three minutes of backoff, the release's readiness bound. The API's
own error responses keep the ordinary retry bound. If the server reports
`active_run_exists` for a new message, the UI attaches to the named run and
does not queue a second message. A waiting user's answer is routed to run input with the
displayed question identifier. Stop requests use
the run-cancel route. The native composer uses padded multiline input; Return
sends its contents, while Command-Return inserts a newline. The composer floats
over the end of the transcript, which keeps the composer's measured height free
below its last row. While the owner reads at the end, a growing answer is
followed so its newest line stays above the composer; an answer taller than the
view stops with its beginning at the top, and scrolling away while it streams
leaves the view alone until the owner returns to the end. The same holds when
a conversation opens on such an answer or one arrives whole, as a scheduled
report does: the view shows its beginning below the toolbar, and keeps it there
while rows above it change height, until the owner scrolls.

A message sent while Veetbot is working joins that run instead of starting
another (ADR-0324), on a server with `AGENT_RUN_STEERING_ENABLED=1`. The
composer stays enabled and Stop stays available. The follow-up shows in the
transcript, dimmed, above "Veetbot will read this at its next step" until the
run reads it at the start of its next step; it does not interrupt a model call
or a tool in flight, and it never answers an approval card. A follow-up is text
only: staged files wait for the next message. The server holds at most eight
unread follow-ups for a run, and the client says so when a further one is
refused. If the run ends before reading a follow-up, the client follows the
run the server started from it; when the server started none, as after a
failure or for a follow-up typed before Stop, the unread follow-ups return to
the message box ahead of any draft. A server that answers
a follow-up with `active_run_exists` (steering off, or a run that takes none)
leaves the composer waiting for the run, as before.

Files can be attached to a message (ADR-0120): dropped on the conversation or
the message field on Mac and iPad, or chosen with the paperclip from Files on
every device and from Photos on iOS. Each file uploads to
`POST /v1/sessions/{id}/artifacts` as soon as it is added, with progress, retry
and removal, and a message may be attachments alone. Images other than small
PNG, GIF, and WebP files are re-encoded as JPEG with a 2000-pixel long edge,
which drops their location metadata. A server without the upload route marks
each file as not accepted, and an answer to a clarifying question or a
follow-up to a working run stays text.

Submitting a top-level message inserts its user bubble before the first network
await. The persisted `user.message.created` event replaces that optimistic item
in place, preserving its position without rendering a duplicate. A submission
failure before server acceptance removes the optimistic item so the restored
composer remains the single retry surface.

The SSE reader parses the response incrementally. A bounded byte-to-line
decoder preserves the empty lines that delimit SSE frames because
`URLSession.AsyncBytes.lines` omits those separators on the supported Apple
platforms. Only persisted session sequences advance the replay cursor;
transient deltas are best effort. It does not infer a gap from non-contiguous
sequence values. Disconnects and overflow reconnect with `Last-Event-ID`,
suspension keeps the logical stream alive, and only completed, failed, or
cancelled run events close it; a reconnect that meets the proxy's restart page waits it out for the same three minutes. Raw reasoning text is discarded at the reducer
boundary and represented by a compact activity indicator. A reasoning summary
contributes only the heading of its latest part, which the indicator shows as
"Thinking: <heading>" until the answer starts (ADR-0144). A failed run renders
the API's public failure message inside the conversation together with its
stable reason and available step and attempt numbers.

The conversation's sidebar title is the window title on the Mac and the
navigation title on iOS, with no repeated heading in the pane. The server
writes a model-generated title a few seconds after a reply ends and changes it
only when the subject moves (ADR-0155), so the client reads the session list
once more ten seconds after a reply it watched ends, besides its 30-second
poll. Beneath it, a
status names only what the run needs from the owner: Needs your approval while
an unanswered approval is pending, Needs your answer for a question, and Needs
you to sign in while a website sign-in is waiting. A run
still parked as waiting for approval with nothing left to decide, because an
answered approval is resuming or a delegated child is working, shows Working…
in the activity indicator instead. Website Access, People and Stop sit in the
window toolbar on the Mac and in the navigation bar on iOS.

The sidebar mirrors the server's authoritative, paginated session index.
SwiftData stores that cache behind the store protocol; if its container cannot
be opened, the client logs the failure and keeps the cache in memory for that
launch, refilled from the index on connect (ADR-0211). The cache contains only
`session_id`, title, agent identity, timestamps, the last known run ID, the
server-assigned folder identifier, and a scheduled session's schedule
identifier. The
client follows pagination until the server returns no next cursor, rejects a
repeated cursor as an invalid response, and reconciles that complete index after
connecting, whenever it returns to the foreground, and every 30 seconds while
it remains open. The first top-level user message provides an optimistic local
title from its first non-empty text block; if that message has no non-empty text
block, the title remains unset. The server stores the authoritative normalized
title; older sessions had theirs recovered from their first user-message
event (ADR-0411). Moving to a new machine therefore does not turn established
conversations into `New conversation` rows.
Server sessions are inserted or refreshed and local rows absent from the
authoritative index are verified with scoped point reads under a bounded
concurrency limit before they are pruned. Those point reads prevent
activity-driven movement between keyset pages from looking like a deletion
without serializing a large history into one request per round trip. Confirmed
pruning also clears the process-local artifact cache. People audit and import
sessions are not conversations: the sidebar skips them and prunes cached copies
without deleting them on the server, because they carry People evidence.
Pruning a cached operational row preserves any focused approval or question the
owner has opened, including when its selection races with the history refresh.
Conversation activity, not selection, updates the server
ordering. Each row's activity timer shows seconds only during its first minute,
then uses minute-or-larger relative units.

On macOS, iPhone, and iPad, a collapsible **Recent** section below search and
New chat, after any Needs you group, shows up to five conversations in
descending activity order, including conversations inside closed folders. Scheduled sessions are
excluded. These are shortcuts to the same conversations: their folder and
History rows remain in place, and selecting a shortcut does not change its
activity or folder. The section starts expanded, remembers the owner's toggle
on the device independently of folder solo mode, and works with older servers
that do not offer folders. An empty history shows no Recent section.

Conversation folders (Milestone 29, `thread-folders.md`) are server state the
sidebar mirrors, never a local organization. The index's `folder_id` is merged
into the cached row on every reconciliation and the server's value wins, nil
included, so a move made on another device lands on the next poll. A server
whose index carries the `folder_id` key is asked for its folders and open
proposals with the history; both are held in memory only. The sidebar then
renders suggested folders, each listing the conversations it would file one
per line, with accept, decline, and for a new folder a rename that accepts it
under the owner's name; then the folders in one section whose label carries
the new-folder control, each a row that
expands to its conversations and whose context menu (a right-click on Mac, a
long press on iPhone and iPad) renames or deletes it or switches solo mode;
then the unfiled history; and every row gains a move
menu listing the folders and New folder. Which folders are expanded is remembered on the
device and changed only by the owner's own toggles, never by a proposal or a
refresh. In solo mode, the default, at most one folder is open and opening one
closes the other; without it every folder starts open. Create, rename, and
accepting under a new name use a sheet whose refused or duplicate name is
shown inline, never in the global error banner; deleting a folder uses the
same confirmation idiom as deleting a conversation and says that the
conversations return to history. `uv run pytest
tests/native/test_folders_m29.py -q` is the native bridge for the folder
journeys.
Unfiling sends an explicit null, so an omitted field can never unfile a
conversation. Every folder mutation — a move, a create, a rename, or a delete —
fences reconciliation when its answer arrives, and a move or a delete also when
it starts, so an index or folder page read while the mutation was in flight
cannot put the conversation back, revive the folder, restore the old name, or
drop the new one. Against a server whose index lacks the key, or that answers 404
or 405 on the folder list, the client makes no further folder request, keeps
every folder control hidden, and renders the history without folders; that unavailability
is contained in reconciliation and never surfaces as an error.

Scheduled sessions never enter a folder (ADR-0113, `scheduling.md`). The
index's `schedule_id` metadata is cached with each row, the server's value
winning, and a schedule with two or more cached sessions renders as one
collapsible row in a Scheduled section between the folders and the unfiled
history, labelled with its newest session's title and holding its sessions in
activity order. A lone scheduled session stays in the history. Groups start
collapsed; the owner's toggles are remembered on the device. Scheduled rows
carry no move menu, and the groups render whether or not the server offers
folders.

The mode switch reads **Cockpit, Chat, Email** in that order. Each regular-width
left pane leads with it, above search or accounts. Sidebars start at 320 points
with a 300-point minimum and a 420-point maximum. The labels remain on one line
at standard text sizes; accessibility text sizes may wrap without clipping.
On iPad, a touch or pointer drag of the sidebar divider changes a shared,
device-local width; VoiceOver can adjust it and a double tap resets it.
A narrower window constrains the displayed width without replacing that choice;
below 672 points the iPad uses compact navigation. The Mac window minimum is
812 points to fit its sidebar, inbox and reader floors.
The top-right More menu exposes Memory, People, Schedules, Persona and Settings
in all three iPad modes; Email has no second utility menu at the bottom.
When Email has less than 660 points beside the sidebar, the selected thread
replaces the list in that area, with an Inbox back button. Wider windows show
both list and reader. Compact navigation and in-progress drafts are preserved.

In compact iPhone and iPad layouts, sidebar rows push an activating chat
destination before selecting a historical session or resetting to a new
conversation. On regular-width iPad layouts and macOS, where the split-view
detail is already visible, those rows activate the detail directly. This
adaptive navigation prevents a compact-width tap from mutating an unbound
sidebar value and prevents a regular-width selection from leaving the visible
detail stale.

A notification tap accepts only the closed, content-free `veetbot` payload
dictionary. If it names a session and run, the client restores the complete
durable transcript before attaching to that exact run. Approval and question
notifications then focus their corresponding card; a cold-launch tap waits for
the saved connection to install before following the same path. The client keeps
only transient navigation focus and never persists notification state; offline
recovery remains the server's `/v1/notifications` authority.

Notification alerts explain the next action, include the tool name for approvals
and device actions when available, and distinguish schedule outcomes and skip
reasons. Schedule alerts also identify the title from the revision that ran and
its scheduled occurrence time, even if the schedule was renamed afterward
(ADR-0091). Conversation text, instructions, recipients, message bodies, run
results, and failure details are fetched after opening the app. Existing clients
can open the enriched alerts because their version-1 tap dictionary is unchanged.

Approvals, questions, and scheduled outcomes wait thirty seconds before push
delivery, giving you time to handle them on another device. A loaded conversation
visible in the active Chat window suppresses its foreground alerts. Active clients
also clear delivered alerts once the server confirms they are obsolete, and
viewing a terminal result acknowledges it across devices. Dismissing the compact
conversation drawer also clears coverage from its removed sidebar sheets;
notification navigation can then acknowledge the visible report. Covered or background
conversations do not count as viewed. Sleeping devices clear obsolete alerts
when next active; a banner already shown cannot be recalled (ADR-0143).

On macOS, **System Settings → Notifications → Veetbot → Allow Notifications**
controls permission. On iOS, use **Settings → Notifications → Veetbot**.
The client checks existing authorization before asking, respects a denial
without showing a repeated application error, and still reports other push
registration failures. After turning permission on, relaunch Veetbot to register
for push delivery. A denied permission is separate from signing: a distributed
macOS build must also contain the `com.apple.developer.aps-environment`
entitlement, while iOS uses `aps-environment`.

### Deleting a conversation

Choose **Delete Everywhere** to remove a conversation from all your devices.
If a task is still working, stop it and wait for it to finish stopping before
you delete the chat. If the connection drops after you confirm, reconnect
with the same account and retry the deletion. A successful deletion is
permanent. Other devices refresh their history when they reconnect.

The client removes the local row and cached files only after the server
confirms deletion. It ignores older history responses that would restore the
row. The server returns `409` for an active run. After deletion, a repeat by
the same principal returns `204`, including after a restart. Other principals
receive `404`. A delayed message retry cannot recreate the deleted chat.
A server release that predates the history routes produces an explicit
server-upgrade message during reconciliation or deletion rather than the generic
unsupported-request response. Initial connection setup propagates that
compatibility failure, or a reauthentication response, back to the settings
form so it remains open instead of reporting a successful save.

Opening a conversation writes notice-level lines to the unified log under
subsystem `com.veetbot.apple`, category `conversation`: the selection, the
restored message and row counts, each superseded or failed load, the end of the
run replay, and, three seconds after selection, the rows held against the
transcript's laid-out content and viewport heights. They carry identifiers and
counts only, never conversation content. When a conversation opens blank, read
them on that Mac with
`/usr/bin/log show --last 1h --predicate 'subsystem == "com.veetbot.apple" AND category == "conversation"'`;
a settled line with rows but no content height means the transcript failed to
draw state it holds. That is how the blank weekday briefing was found: on
2026-10-19 it settled at two rows and 208 points of content in a 991-point
window, about a fifth of its real height, and drew nothing. The transcript is
therefore laid out eagerly rather than in a lazy stack.

When the selected run is already terminal, its saved messages remain visible
while activity replays into a separate reducer. Only a completed replay publishes
the reconstructed state, so historical tool counts and intermediate run statuses
do not move the transcript. Cancellation or an interrupted replay preserves the
saved transcript; active runs continue to publish live events on every Apple client.
Sending a follow-up cancels unfinished replay before adding its optimistic message,
so a delayed historical snapshot cannot overwrite the new submission.
If submission fails, replay resumes only if that same conversation and terminal
run still own the view; switching conversations prevents the old replay from returning.
Each approval is fetched once per historical replay, even when later events name
the same request. On Mac, approval notifications target the corresponding card
in the attention dock; the dock remains visible independently of transcript scroll.

## Agent activity and artifacts

The timeline includes generic, collapsible tool activity, approval checkpoints,
clarifying questions, working state, and artifact links. Tool presentation is
driven by effect and risk taxonomy rather than a per-tool icon table. Structured
sandbox and workspace results receive terminal and file-preview treatments when
those fields are present. Conversation text renders Markdown headings, emphasis,
links, lists and task lists, block quotes, thematic rules, code blocks, and
tables. Every fenced or indented code block, including shell and CLI blocks, has
a labeled Copy action that writes the block's exact contents to the platform
clipboard and confirms the completed copy. Wide code blocks and tables scroll
horizontally rather than compressing their contents past readability. Messages
and tool calls retain their first-seen event order as later status events update
an existing tool card. Approval rule internals are intentionally not shown.

When an unconnected chat names a website the owner has a saved login for, the
server records an offer and the transcript shows a card ("Connect and
continue", or "Sign in and continue" when the login needs the owner) with Not
now. The app reads the offer from `GET /v1/sessions/{session_id}/website-offer`;
accepting connects that profile to the chat through the existing Website Access
flow, after a device sign-in when the login needs the owner, and nothing
connects on its own (ADR-0251).

When a website signs the owner out during a run, the run pauses on a docked
Sign-in needed card naming the website (ADR-0280), and the transcript shows
"Waiting for you to sign in. See below." Sign in to that website opens the
device sign-in, and the run continues on its own once the sign-in is verified.
The Mac Activity panel points to the sign-in card. While the run waits for
verification, the card offers sign-in and Stop task with no reply field.
When the server reports `browser.authentication.resumed` for the same run
and question, the card disappears immediately. The activity line says
"Sign-in verified. Resuming…" until a worker claims the task, then
"Sign-in verified. Task resumed." A saved login alone never dismisses a card.
An accepted manual reply also clears its own card immediately.
A pause that names no saved login offers Open Website Access instead, and a
pause that no longer waits for a verified sign-in adds I've signed in; Stop
task ends the run.

On the Mac, Chat’s Activity panel shows the objective, completed step count and
individual step statuses when the run publishes a task plan. Select a local
editing progress link in a reply to open the job in Activity, including when
the panel is closed. The panel also finds jobs in completed editing tool
results and saved assistant replies. People chats show the same progress and
preview inline. Activity shows the latest job by default and lets you select earlier jobs
in the conversation. The selected job reports its stage independently of the
chat run. A review with a known range count shows a progress bar, and a
completed render offers playback of the verified preview.

While a browser call runs, its activity line names the current phase (Open
page, Wait for page, Read page, Send action and the like) with the elapsed
seconds, from transient `tool.call.progress` frames (ADR-0306). A script
Veetbot writes in code mode (ADR-0342) is an ordinary `sandbox.run_code` tool
call in activity, with no treatment of its own; its approval card is described
under Build and connect.

Approved checkpoints collapse automatically to a summary showing the action and
whether it was approved once, allowed for the task or allowed for the request. Selecting the summary
expands the original details for inspection without restoring decision controls.
This applies to generic and website approvals, inside tool cards and standalone
in chat, including approvals loaded from history. Pending requests remain open
until the server confirms approval; a failed resolution leaves them actionable.
While a decision is on its way, the card disables its controls and the chosen
one shows progress (Approving…, Allowing…, or Denying…), so a second tap sends
nothing.

Every finished message with text has Copy and Select Text (ADR-0122): labelled
under an answer, icon-only under the owner's own messages and at accessibility
text sizes. SwiftUI selection stops at each rendered paragraph, list item, and
table cell, so Copy writes the whole message at once, rendered from the same
Markdown parser as formatted RTF, semantic HTML, and plain text without Markdown
symbols, with no text color so a dark-mode copy never pastes white. Select Text
opens the message in a native read-only text view (`NSTextView`, `UITextView`)
where any range, or all of it, can be selected and copied with its formatting;
the view keeps a selection when the transcript redraws. Each Markdown parse
allows up to 32 columns per table and 4,096 table cells in total, including
headers and empty cells added to short rows. A table that exceeds either limit
stays literal text in the transcript, artifact preview, Copy, and Select Text.
A file the agent exported
arrives as a button under its answer and opens the artifact viewer, which on the
Mac opens at a reading width.

Adjacent finished tool calls collapse into one count-labelled activity bundle
("3 tool calls"), whichever tools they are and whether each completed, failed,
was rejected, was unavailable or needed correction; the summary gives the
outcome counts. Expanding it preserves access to each call's name, status,
arguments, result, and risk. The bundle shows the highest individual risk. An
error result on a completed call is displayed as failed. Messages, unknown tool
names, pending approvals, queued or running calls, policy denials, and
uncertain outcomes break the bundle; a call the owner denied at its approval
joins the bundle as denied once that approval is settled.

Artifact metadata and bytes are fetched separately. The process-local content
cache sends `If-None-Match` and reuses bytes on `304`, retains at most 32 MiB,
and evicts least-recently-used values. It is cleared when the app leaves the
foreground, the connection changes, or credentials are forgotten; it never
writes artifact bytes to disk. Artifacts can be previewed or exported through
the operating system file picker. The Mac viewer uses a single-pane sheet with
Close and Download controls; loading a file does not rebuild navigation columns.
Cancelling the save picker keeps the viewer open, and saving preserves the
original bytes, including SVG files whose preview cannot be decoded. Markdown
artifacts use the same bounded native reading renderer as Chat, including
headings and tables. Other text remains literal in the artifact inspector.

### Generated webpages on the Mac

Click an HTML file attached to a chat reply to read it in a resizable window
beside the conversation. From the Artifacts inspector, choose **Open Page** to
open the same window. Use Download in the inspector to save the original file.
Ask Veetbot to attach a self-contained HTML file and to keep its filename when
revising it. An open preview follows new attachments with that filename in the
same chat. Opening an older attachment initially shows the version you clicked.

WebKit renders the downloaded bytes locally. Inline styles, MathML, SVG and
native HTML controls such as expandable sections work without JavaScript.
The preview disables page scripts and external resources. See
[the page preview decision](adr/0357-generated-page-window.md).
The macOS UI regression loads an SVG from a reply, cancels a download, then saves it and
compares the exported bytes.

### The Mac right panel

On the Mac, Chat and Email each have a right panel (ADR-0237; MagicPath
merry-moon-8243 and clever-village-5022), a column on `paperDeep` behind a
hairline the owner can drag between 260 and 440 points; Cockpit's details
panel, 280 to 440 points, is its own column (below). One toolbar button, contributed only by the
active mode, shows or hides it (⌥⌘I), and the panel has its own hide button.
Each mode's width and the owner's open-or-closed choice are kept on this Mac
(`veetbot.inspector.<mode>.width`, `.open`). A window narrower than 1,100
points starts with Chat's panel collapsed, and narrower than 1,300 points
Email's, whose inbox and thread already take three columns; crossing the
threshold collapses or restores it without recording a choice. When the owner
opens Email's panel in such a window, the mailbox sidebar and the panel take
turns so the thread keeps its reading width: the sidebar folds away (its mode
switch, search and collections move above the inbox) until the panel closes or
the window widens, and the window's sidebar button brings the sidebar back by
folding the panel. Neither is recorded as a choice or changes the window's own
sidebar state, which macOS restores at the next launch.

Chat's panel has two tabs. **Activity** holds a card naming what the run is
doing (running, waiting for an approval or an answer, finished, failed or
stopped) with its call count, the working notes, and every tool call the
conversation holds, grouped under the owner's request that started them and
numbered across the conversation. Each call exposes the result content and
trust supplied by its events, with arguments and risk when the payload includes
those invocation details. **Artifacts** lists every file or image found in the
conversation's tool results and messages, each once with the call that made it,
and previews the chosen one in place with Download. There is no session
artifact list on the server, so the list is as complete as the loaded
conversation. On the Mac tool calls appear only in the right panel, including
when that panel is hidden; the toolbar button opens it. The transcript renders
messages without tool rows or work strips, and its scrolling follows those
messages rather than the tool count. A file chip opens its preview in Artifacts.
The working notes leave the top of the transcript. Approvals and clarifying questions stay docked above the
composer. iPhone and iPad keep the inline strips, the working-state disclosure
and the viewer sheet.

The current public SSE contract exposes tool result content and trust but does
not expose every invocation's stored `structured_result`, effect classification,
or a general tool-detail route. The client therefore renders those richer
specializations when the event payload contains them and otherwise falls back
to the public content/trust view. The server additions for authoritative history
and deletion are limited to the session list and delete routes described by
ADR-0050; no richer tool-detail route was added.

## Memory and People

Memory opens from the toolbar (on iOS, from the More menu) with three
collections, Memories, People and Synthesis (the merges and summaries Veetbot
made from overlapping memories, to review or undo); the server mounts its
routes when `AGENT_MEMORY_API_ENABLED=1`.
**Memories** lists the principal's governed beliefs with status and
type filters and a flag toggle that shows only memories needing review; every
email-derived memory arrives flagged. On the Mac the sheet has three columns:
a group sidebar on deep paper (Review: Needs review; Browse: All memories, each
belief type and the People directory; Maintenance: Synthesis), the list, and
the detail; it replaces the collection picker and the review and type
filters, and each memory group shows its number from the counts route
(ADR-0224); an older server leaves the numbers off. A flagged memory asks "Is
this right?" in an amber-edged card with Looks right (the `dismiss` outcome) as
the filled capsule and Fix the wording, Not true and Not relevant here as quiet
ones; the Review menu offers the same with Edit wording for any live memory and
Delete memory, and a row can be swiped to delete after a confirmation (ADR-0117,
under `memory.write`). Fix the wording and Edit wording open one sheet: saving
supersedes the memory with the owner's words through the `changed` review
outcome, the detail then shows the new memory, and the earlier wording stays on
the server as history and does not form again (ADR-0224). Under "Where this came
from" the detail lists up to five cited sources: the owner's own words as a
quote, and an email, text, call, schedule or tool source by where it came from,
never its text. A deleted statement does not form again; its original messages
stay at their source.

**People** (Milestone 28, under `people.read` and `people.write`) lists the
people the owner knows or writes to (ADR-0121) in the A2 sections: Needs you
(the server's review filter: people known only by a name or role), Recent (the
server's newest-interaction order), Everyone and Pinned, then Possible
duplicates (each pair answered with Merge or Keep separate, ADR-0125) and All
identities. The collection picker shows each number from `GET /v1/people/counts`
(ADR-0227); an older server leaves them off. Needs you also lists the replies
the owner owes someone that are overdue or due within fourteen days, earliest
first: such a row reads "Needs you · Reply about the lease · due Friday" with
Done and Not needed beneath it, which send the existing commitment correction;
a person waiting to be identified reads "Needs you · Who is this?". Recent rows
say when the last contact was. A person's profile leads with Ask Veetbot about the
person, then Email and Call when a current address or number is known: each
opens Chat with a request naming the person, so sending keeps its confirmation
and a call its card (a number from People never counts as the owner's own,
ADR-0213). It shows names and contact details, relationships, a history
timeline that includes email summaries (ADR-0126), open threads, and facts
with Inspect evidence and correction actions; Manage person holds Merge with
another entry (a previewed merge), Repair identity and Forget person. Import history analyses selected chats or mail accounts under a
date range, record limit and spending cap; see
[People operations](people-operations.md).

Memory, People and Schedules draw with the A2 tokens. Each list sits on paper
with hairline rows. A memory row leads with its kind in small capitals and the
day it last changed, then the statement and where it came from, with "Needs
review" in amber; the People directory shows initials on a teal wash beside
each name and, on the Mac, marks the chosen person with the selected tint; a
schedule row leads with a calendar glyph, the name beside its state, the
instruction's preview and the cadence with the next run. A memory or a
schedule opens as a reading page: the statement, or the schedule's name on the
Mac, in the serif face, then its record as titled groups of key-value lines on
surface cards, the schedule's instruction on a deep-paper block, and a flagged
memory's reason in an amber-edged card. Mac and regular-width iPad keep the
Memory collection sidebar, records and selected record in three columns. The
People sheet likewise keeps its Directory and Maintenance navigation beside
the people list and selected profile, with server counts beside each collection.
Compact screens push records from the list. People also uses that full-width
navigation at accessibility text sizes on iPad, so its labels remain readable.
In that layout, search stays above the list and large-text actions stack vertically.
The sidebar’s merge guidance uses medium-weight ink for legibility on 1x Mac displays.
For the three known iOS directory contrast findings, ADR-0235 requires measured
screenshot contrast of at least 4.5:1 against the expected semantic palette.
The audit retains the finding and measurement; missing evidence and all other
findings still fail.
Schedules groups its index by state,
keeps New schedule above it, and shows the selected schedule beside it on Mac
and regular-width iPad. The synthesis journal keeps its list
with teal text for its actions. A person's profile keeps its sections and
actions: Ask Veetbot is the filled capsule, Email, Call and Pin hairline
capsules, Rename quiet; Manage person holds Merge with another entry, Repair
identity and Forget person. The Review
menu, swipe-to-delete and every People journey keep their controls.

Schedules (ADR-0225) can be created and run from the app. New schedule opens a
sheet where the owner describes the work in plain words; once typing pauses,
the server reads it (`POST /v1/schedules/drafts`) and the sheet shows "Veetbot
understood: <cadence> · first run <time>" before anything is saved, and Create
posts the server's own definition with an idempotency key. A schedule's page
offers Run now (a one-off run that leaves the cadence alone, under
`schedule.run`), Pause or Resume (Pause's toast offers Undo), and Stop behind an
inline confirmation, which cancels future runs and keeps the record in Recent
History for thirty days; it is never called Delete. A Delivery group holds
"Only notify when something needs you" and the per-run spending limit, a
Website access group picks the signed-in site its runs may use (ADR-0154), a
Scripts group holds Run scripts without asking (ADR-0342), and
Recent runs lists the latest occurrences with their outcome and Open report in
Chat, which closes the sheet and opens that conversation.

## Milestone 26 client modes

The approved [email experience](plan/email-experience.md) adds Chat and Email
presentation modules on iPhone, iPad and Mac, sharing the existing connection,
identity, agent, persona and memory. The mode shell preserves Chat streaming,
composer and navigation while email uses scoped server-owned projections and
versioned drafts. Foreground-only refresh, adaptive layouts, exact-send approval
and all existing transport-only client boundaries remain mandatory. Milestone
26's new native evidence is required independently of existing Apple gates.

`AppCoordinator` retains the Chat and Email view models and the mode shell keeps
every mode's navigation tree mounted. The shell has three modes, Cockpit · Chat
· Email in that order (`ClientMode`, its own file; docs/plan/cockpit.md), and
every mode-dependent surface switches over all three: the mode bar and its More
menu, the mounted trees, the Mac toolbar and window title, the right panel's
width table and label, and each mode switch. On the Mac the switch is the first
thing in each mode's left pane (MagicPath merry-moon-8243, cozy-evening-6871,
merrily-city-4157): above Chat's search and New chat, above Email's Search
mail, and above Cockpit's widget list; the mode bar returns only while that
pane is hidden. Cockpit shows its native unavailable state ("Cockpit isn't
available yet", `cockpit.unavailable`) until a server offers its routes. On
the Mac its chrome follows "Mac — Cockpit · A2" (MagicPath merrily-city-4157;
docs/plan/cockpit.md, "Per platform"): the toolbar's title, Live pill and
summary, shortcuts, three-step appearance, Arrange and details toggle; a left
pane of Needs you, Widgets with their freshness and This screen; and a
details panel. Both side columns resize and keep their widths on this Mac
(`veetbot.cockpit.sidebarWidth`, `veetbot.cockpit.panelWidth`).
The board is one web view inside that chrome. An empty board says "Your board
is empty" and points to Chat; a server that has not exported its runtime says
"The board isn't ready on this server". Choosing a widget opens its details,
the right panel on the Mac and a sheet elsewhere: its Feed, Private settings
with Save settings, History with Revert, import failures, Remove from this
screen, Delete widget… and Restore. A widget that stopped the board is held
out as Paused with Try it again. The Board options menu holds Night watch,
the iPad's Keep screen on, and Arrange board, which sets each widget's size
and order for this device class.
`uv run pytest tests/native/test_cockpit_m35.py -q` is the native bridge for
the Cockpit acceptance checks. Email uses the Chat connection's authenticated
transport. Its compact navigation opens a thread from the inbox; regular iPad
and Mac layouts keep a mailbox sidebar beside the list and thread detail.
Important is the initial collection and the one each switch into Email opens;
Inbox, Needs you and Handled are distinct server collections (ADR-0231). Inbox
leaves out mail the server ranks below 0.1 relevance, which Other mail and
search still reach; Needs you keeps low-ranked reply requests (ADR-0329).
Counts cover the filtered collection before pagination;
older servers omit them. Same-query background reads retain the last confirmed
counts while loading or after a transient failure; a changed query clears them.
While an archive waits for Gmail's confirmation the counts stay on screen, each
less the conversation the archive has hidden, and return to the confirmed value
if the row is restored.
Account filtering, search, Important / Other mail,
per-account freshness and historical coverage remain available. Every list
scrolls on every device (ADR-0326): a read fetches up to 100 conversations and
the next page loads as the end of the list scrolls into view. On iPhone and
iPad a More mail button (More important in Important) appears only to retry a
page that failed to load, and is disabled while pressing it would do nothing.
A list stays as deep as it was loaded when a row leaves it or the owner comes
back to it.
Rows read newest first by each
conversation's latest activity; background updates keep the rows on screen,
slide arrivals into place and move a conversation with new mail up (ADR-0234).
Returning to Email refreshes the loaded rows in place rather than clearing them. Opening Email or returning it to the
foreground starts refresh; the client admits a new refresh every sixty seconds
while Email remains visible, and stops admission when hidden or backgrounded.
Transient operation-status failures retry the same operation with bounded
backoff, stopping after three consecutive failures until the next active
refresh. Cancellation and responses from an old connection do not become
visible connection errors. Refresh failures survive successful cached reads
until a refresh completes; a recovered thread read clears its own error while
preserving errors from editing, feedback or send actions.
Messages appear as soon as the thread response arrives, even when an older
server requires a separate draft read. Foreground polling reuses a pending initial
thread read from the same activation instead of replacing it with another request.
Accounts awaiting their first update show a pending message; the client shows
an account failure only when the server has recorded a refresh error.

The wide Email sidebar contains the Cockpit · Chat · Email switch, search, New chat,
pending chat attention, Mail navigation for Important, Inbox,
Needs you and Handled, Suspected spam, Subscriptions, Email learning and Find other mail under More, and the account picker.
On the Mac it follows the clean reader design
(MagicPath cozy-evening-6871): the Cockpit · Chat · Email switch and Search mail lead,
then a Mail section (Important, Inbox, Needs you behind an amber dot, Handled,
with counts), a More section (Suspected spam, Subscriptions, Email learning, Find other mail), any
pending chat attention, and the account picker; a bottom row opens New chat, Chat, Memory, People,
Schedules, Persona and Settings. On the Mac the window's sidebar button hides
it together with Chat's sidebar; the mode bar with the mode switch and More then
returns, and account, search and collection pills sit above the inbox.
This visibility binding is Mac-only; iPad retains UIKit-managed split navigation.
Sender and attachment reveals are consumed once the Email panel mounts, including
when it was closed; changing threads clears an unhandled reveal. Thread changes
and panel dismissal also cancel transient highlights. Sender cards
refresh People context for the selected message’s date, even for the same sender.
On iPhone and in compact iPad windows, tap the Email title to switch between
Cockpit, Chat and Email. Search replaces the title row until Cancel clears the
query. The sliders open Mailboxes for accounts, Other mail, Suspected spam,
Subscriptions when available and mailbox status. Update problems also appear
on the inbox. More offers Refresh mail, Email learning and appearance alongside
Memory, People, Schedules, Persona and Settings.
Important, Inbox, Needs you and Handled show their counts in one row. A teal
underline marks the selection. The row scrolls if larger text or counts need
more room. Only a selected account or secondary mailbox adds a subtitle.
On regular-width iPad the heading retains its count and appearance toggle.
On the Mac the toolbar shows the collection in semibold, the attention count
in faint ink ("Inbox · 2 need you") and the appearance toggle above a hairline.
Important uses the existing relevance threshold, including while searching.
Suspected spam lists only uncleared flagged Inbox mail.
Larger layouts keep Find other mail. Navigation counts cover the
account and search before paging and are omitted when an older server supplies none.
The canvas references for this navigation are Mac revision `470590720605032448`,
iPad revision `470590874544406528` and iPhone revision `488446456387219456`, in
MagicPath project `462051782995116032`.
On the Mac all four Email columns take the width the owner gives them, each
kept on this Mac and restored at the next launch (MagicPath cozy-evening-6871):
the sidebar's hairline drags it from 300 to 420 points (320 before any drag,
`veetbot.email.sidebarWidth`), a native split divider drags the inbox from 260
to 480 (300 before any drag, `veetbot.email.inboxWidth`), the right panel's
hairline drags it from 260 to 440 (below), and the reader takes the rest. Its contents fill that width with fixed edge
padding, without the former 680-point cap (ADR-0304).
Dragging the sidebar or the panel wider stops where the reader would fall
below 420 points; a double-click on either hairline returns its column to its
starting width. A window too narrow for the chosen widths squeezes the reader
to 250 points and then the sidebar, without replacing a remembered width.
The widths, selected thread and loaded rows survive mode switching, and the
modes cross-fade.
Rows follow the A2 Email reference: a Handled circle leads each row (empty
while the conversation is in the Inbox, a filled teal check once Gmail has
archived it, the same reversible label change under the same Archive in Gmail
name), then the correspondent's name in semibold (the address only when the
sender gave no name, each person once) with a recency label in faint ink (the
time today, Yesterday, the weekday within the week, then the date), the
subject, Veetbot's one-line gist, and a short state chip: an attention state
("Needs reply", "For your attention", "Check send status") on an amber wash, a
draft state on teal, and a handled, archived or reported conversation in soft
ink with no wash. The reason for inclusion is read in the conversation, not the
row (ADR-0234). On iPhone an amber “Needs you” label sits beside the sender.
Larger text and warnings about approval or delivery get a separate line.
Handling or archiving a thread keeps draft
warnings visible. If delivery is uncertain, reopen the thread to inspect
the read-only draft. Routine state chips stay out of the list.
The account label appears only when more than one account is
connected. On the Mac the selected row takes the `selected`
tint with no border; on touch the rows run full width above hairlines. The
Important / Other mail control is a segmented control on the Mac and filter
pills on touch. Full text stays available in the reading column. The five
initial priorities fit without scrolling in a 1200 by 900 Mac window at the
default text size. Larger accessibility text can expand rows naturally.

Thread detail opens with the subject in the display face and "sender · date"
under it, with the Archive in Gmail capsule and the thread menu on the line
above. On a compact iPhone, where the thread is pushed, Archive (as an icon)
and the thread menu join the back button in a paper navigation bar instead,
so nothing scrolls beneath the back button. Veetbot's gist sits behind a
two-point teal rule. On iPhone the single sender line opens account, date
and priority details. For a single message it also reveals the full sender,
recipients and View in People. A request for a reply keeps its reason beside
the gist. The message follows directly, with Show original below the text
when a cleaned version exists. On larger screens the state and reason stay
beside the gist and the message retains its own sender line.
A forwarded copy below
that sender's note folds behind **Show earlier replies**, including the reader's
`Forwarded from` attribution and dashed `Forwarded message` headers. Its nested
replies and disclaimers remain available in that expansion. A forward
without a note stays visible. When plain text and HTML carry the same earlier
reply, a blank quoted line separates its paragraphs. Details present only in
plain text stay with that reply, so its other paragraphs appear once.

The Apple reader renders up to 16 levels of nested quotes and shows any
further quote markers as text.

The reading text leaves a sender's signature out
at every quote level; Show original still shows it, and People takes the
sender's title and phone number from it (ADR-0336). Two or more messages
follow as a conversation (ADR-0301; MagicPath peaceful-flood-7871): the owner's
bubbles on the right, others' on the left under an initials avatar, each showing
only the writer's own words with **Show full email** for the rest, writer chips
that fade the other writers, and amber markers where a side conversation leaves
people out. A complex thread opens on **Brief** (smartly-flood-5857) with a
Conversation | Brief switch: each writer's latest point, the side conversations,
the files and who was only copied. The Mac thread is a clean reader instead (ADR-0237; MagicPath
cozy-evening-6871): the account, the gist and state line, View in People,
Message details, each message's Reading view switch, the attachment names,
Unsubscribe and the spam flag leave it for the right panel's **Context** tab.
A sender's name opens their card there with that message's From, To, Cc and
date, and one line per message counts its attachments and opens their list.
Context leads with any spam flag, then Veetbot's summary (a thread not yet
assessed says "Assessment pending" once), why the thread is in the priority
list (its level and reason), the sender, Teach Veetbot, the attachments
(listed, each with Save), the draft's state with a way to ask for one, and a
Thread card with the account, the Gmail state and one Show original switch
for the whole thread; its
**Activity** tab replays the draft run's events and shows the calls that made
the draft. Elsewhere a "Teach Veetbot" card on `paperDeep` below the
conversation opens into the same scoped
feedback (thread, person, kind of content; Important / Less important; reply
need). Importance and reply need are two separate choices: each row marks the
choice made, both can be chosen for one thread, and each reports what was
applied with its own Undo. What the owner has typed and chosen there stays with the open thread: replying, closing the reply or changing the panel's tab does not clear it. Topic feedback uses selectable
chips and still requires an explicit topic. The thread menu offers Mark handled
and Mark not handled separately from Archive in Gmail. On Mac, iPad and iPhone, the reply body grows inline below the conversation.
The recipient line opens the envelope for editing. Close saves the draft
before returning to the manual and Veetbot reply choices; a discarded or sent reply returns to them too. On iPhone and iPad the reply is brought into view above the keyboard. Anything
the draft waits on (new mail in the thread, an unknown send status, a pending
approval, an edit from another device) is one amber-ruled card that names the
decision with its action beside it; a save refused because another device
edited the draft shows only that card, never the refusal as a second error.
Send is the filled capsule (⌘↩): one press consents to the exact reply and
parks it for the undo window, during which the button becomes Undo. Its fill recedes
toward the server deadline, and Reduce Motion keeps it static. A confirmed send reads Sent (ADR-0279). Draft
options is a quiet icon menu beside the send action, and Refine with Veetbot
folds its field and button into one row. While Veetbot rewrites the reply the
Refine draft button shows a spinner and "Refining…", with the current
preparation step beneath it, until the new draft arrives.
The reading view keeps the reply choices, Reply and Draft with Veetbot
(Continue reply and Use Veetbot draft once a draft exists), at the bottom edge,
and Discuss in Chat below the conversation while no reply is open on larger
screens. On iPhone, Discuss in Chat lives in the thread menu. Choose a reply
to open the editor, even when a draft is ready. Send progress, Undo and
decisions that need attention remain visible while reading. If Email
refreshes the same conversation while Draft with Veetbot looks for a saved
reply, the original press continues. If new mail or a changed draft arrives
during the lookup, the reader asks you to review the change before drafting.
The Email learning, Draft history, pending-approval review and unsubscribe sheets
share `EmailSheetHeader` (a display-face title and a quiet way out); the
Subscriptions census takes the same row and capsule styles.
A compact mailbox-status disclosure retains
per-account freshness; incomplete scans and account failures remain visible in
its collapsed label. Archive guidance lives inside that disclosure and each
checkbox retains its explicit Archive in Gmail label and help. Historical
coverage lives in the scrollable Email learning
pane. Only the active mode contributes toolbar actions. The shared root owns
the Mac window toolbar, independently of the mounted Chat and Email panes.
It presents the active mode's controls in the trailing area so Settings, Memory,
Persona, and Schedules remain visible independently of the sidebar width.
The mounted navigation panes fit the available window height so mode controls
remain reachable in the default Mac window as well as larger windows.
Archive in Gmail is available beside each inbox row and in thread detail on
supported accounts. Checking it removes the row immediately while the server
archives the conversation asynchronously. Normal progress and success stay
silent; a failure or uncertain outcome restores the row with an error. The
owner's own reply syncing into the thread does not cancel an archive made just
after it; new mail from anyone else still does (ADR-0337). The
client retains confirmed mailbox state, row order and unsaved replies, and
keeps other rows actionable. Pending rows stay hidden through refreshes and
status checks resume when Email reopens. An archived conversation found in
Other mail can be moved back to its originating account's Inbox.
Archiving the open conversation, from its inbox row or the reading pane, clears
the pane immediately and opens the next visible conversation, or the previous one
when archiving the last row. With no remaining rows, the pane becomes empty. Loading the successor does not wait for archive
admission or completion, and a later archive failure does not replace the new selection.

On Mac, externally hosted email images appear at their positions in the reading
text after **Load images** is pressed for that message (ADR-0304). The control
explains the possible open disclosure. Loading is never automatic or remembered
for a sender; a failed image offers **Try again** while the text stays readable.
The server returns bounded JPEG renditions without exposing raw HTML to a
WebView. Older cached mail needs its source read again to gain image references.
When the stored text exactly matches Gmail's legacy tag-stripped HTML fallback,
the reader derives both text projections from the retained HTML. This prevents
stylesheet and hidden text from being restored as supposedly missing prose.
Genuine plain-text alternatives still contribute missing paragraphs; the original
body stays unchanged. Paragraph wrappers inside HTML list items keep their first
text beside the bullet.

The reading column separates the attention summary, original conversation and
reply composer. Teach Veetbot expands on demand, while
the persistent Reply action reaches the editor without scrolling through
the conversation. The "Reply to" recipient line stays visible; From, To, Cc, Bcc and subject expand together
from it and initially open when copy recipients are present. Draft options collect save,
history, writing-example endorsement and discard. Send is the primary composer
action; the exact-message review sheet remains only for a draft already
awaiting approval through the older proposal path.
Native interaction coverage checks the five-row inbox, divider dragging and
width preservation across mode changes and relaunch, the reply shortcut,
optional feedback, recipient-field discovery and separation of Chat and Email
toolbar actions in light and dark appearance. Email draws on the A2 tokens: paper behind the
list and the reading column, teal for the gist rule and draft states, amber
for attention, and filled capsules that keep contrasting text.

Thread detail renders text and attachment metadata without remote content.
A researched reply can include up to ten files totaling 25 MB. Review the
attachment names with the recipients and body before sending. If the selected
files exceed the limit, Email reports a preparation issue. A preparation issue
names only a required file or source: a reply that turns on a decision only the
owner can give is still drafted, with that point left open.
Save on an attachment keeps a copy in the email's chat (ADR-0296), where it arrives on
a reply and appears in Artifacts. The control then reads "Saved to chat" until the
connection resets; a file over 32 MB says so instead, and a failure offers Retry.
Feedback distinguishes people, topics, thread importance and reply need, reports
the applied scope and judgment, and supports Undo. An importance judgment and a
reply-need judgment stand side by side; neither replaces the other's
acknowledgment or Undo. Changing the target clears
the previous person or topic value; person feedback requires an explicit choice.
Learning controls expose pause/resume, scoped resets and explicit source
exclusion. Draft edits autosave
with optimistic revisions; conflicts preserve local and server versions, and
draft history can restore earlier text into the editor. Typing continues while a
save is in flight, so Send settles the newest revision through bounded
save attempts before freezing one, and reports a save that will not settle rather
than freezing text the owner cannot see. A press the server refuses because mail
arrived shows that mail in the stale notice, and Undo within the window returns
the editor with the text intact. A failed owner action is reported beside
the control that caused it, and a failed mail read with the conversation it could
not refresh; an action refused far from its button reads as no action at all. Use as writing example, in Draft options,
can explicitly endorse the displayed wording as an example after saving any
edits; a save conflict prevents endorsement. The action binds the current draft
revision and preserves the learning pause state. The learning pane discloses
historical/Sent analysis, shared memories and style, and hosted-model processing.
Coverage counts describe threads retrieved, not completed semantic analysis.
Review & Send verifies
the approval's exact tool/account, provider thread, recipients, subject and body
against the frozen draft before presenting the existing approve-once action.
Because the approval view truncates a string over 512 characters, a reply longer
than that is verified through the published `argument_digests` entry for that
argument, which proves the whole value rather than the retained prefix; a
truncated argument with no digest stays unverifiable and is refused rather than
presented. The client never invokes Gmail or substitutes a retry send after
uncertainty.

Mail and unsaved edits stay in process memory; there is no durable offline mail
cache or authoritative offline write queue. A connection change, forgotten
credentials, reauthentication failure or denied email read scope clears Email
state. Unsupported servers show the Email capability as unavailable while Chat
remains usable. `EmailViewModelTests` covers conflict preservation, exact approval
matching, refresh admission, account isolation, cursor and expanded-list
handling, feedback scope and late-response isolation; native UI journeys cover
mode switching, keyboard editing, learning controls and explicit send review.

Run `uv run pytest tests/native/test_email_m26.py -q` for the three executable
native Email gate checks. This integration-marked bridge invokes real Swift
tests and focused XCTest journeys on Mac, iPhone and iPad, then verifies the
fresh xcresult pass counts with no skipped or expected failures. The iPad lane
also exercises compact navigation through a DEBUG-only launch-time size-class
override; ordinary launches retain the system's size class. Shared-state and
foreground checks also execute the backend's shared-profile/context and bounded
refresh-admission regressions. These checks need full Xcode and both simulator
families, but no database or live mailbox. The Mac journeys run inside the
local Tart VM described under Build and connect, through
`tests/native_mac_vm.py`, so they never take over the desktop; setting
`VEETBOT_NATIVE_MAC_ON_HOST=1` runs them on the host instead. Without the VM the
check still runs the simulator journeys and then skips. An unavailable Apple
lane is skipped by pytest and remains an unpassed active gate in the gate
report.

## Call results and text messages

Call results show the retained summary first, provider duration and date when
available, and the transcript under What was said. Truncation, unverified
caller statements, local retention and separate provider retention remain
explicit. Call again and Something is wrong stage an editable Chat follow-up
without sending, redialing or reporting anything; existing draft text is kept.
Only the call identifier enters that draft. Pending, active and erased records
offer no follow-up. Deleting call content retains its exact confirmation.
After a call the owner asked for in an ordinary chat ends, the server adds a
report to that conversation saying how the call went, usually a minute or two
later; the New call result notification and this sheet are unchanged (ADR-0325).

Texting is off until the owner turns on Send texts from this iPhone under
Settings → SMS integration; while it is off the device never declares the
capability. The Forward Message to Veetbot Shortcuts action, set up as the
[deployment guide](deployment.md#the-sms-capture-ceremony) describes, passes an
incoming text to Veetbot under the same switch. The SMS sheet adds the recipient and an explanation that the text comes from
this iPhone, above the system Messages composer. The system's Send tap and
compose delegate remain the sole send confirmation. The prototype's timer and
manual "I sent it" control are not completion evidence and are not implemented;
there is no duplicate approval step (ADR-0081).

## Subscriptions

Unsubscribe assistance (Milestone 31, `plan/email-unsubscribe.md`) adds a
Subscriptions surface to Email mode, in its own `EmailSubscriptionsViewModel`.
The entry appears in Mailboxes on compact screens, in the navigation bar on
regular-width iPad and in the shared Mac window toolbar only while an account reports
`unsubscribe_supported`. The open Mac window updates that entry when accounts
finish loading or the connection is cleared. A server or account that advertises nothing shows no
entry and no thread action, and the client never substitutes another command
for the missing one. Rows come from `GET /v1/email/subscriptions` in the order
the server returns them, filtered by account and state and paged by cursor;
each row shows the sender, how many conversations arrived in the window, when
the last one did, what the sender offers in plain words, and its state.
The census is a flat list with a direct Unsubscribe or Try again action beside
eligible senders. That action opens the same exact confirmation as the detail
page; it never sends on the first click. Opening the sender reveals its full
detail beside the census on Mac and regular iPad, or pushes it on compact
screens. Closing the detail returns all available width to the flat census.

Selecting is explicit and bounded. Selection stops at twenty-five, and Select
all additionally skips protected senders and any row that is not eligible —
unverified, offering no mechanism, or already decided. An unverified row reads
*Checking…* and cannot be selected, while Keep and Report spam stay available
on it. Unsubscribe on one row, or *Unsubscribe N*, opens one confirmation that
names every sender with its mechanism — *One-click request to example.com* or
*Sends an email to unsub@…* — states that an unsubscribe cannot be undone, and
says *Existing Inbox mail from these senders will be archived*: the client
always asks for that cleanup, with no separate choice.
Confirming is the consent and sends exactly one command. The unsubscribe
address is never part of a client projection: a target carries a subscription
identifier, its evidence digest and its expected revision, and nothing else.

Rows then read *Unsubscribing…* and settle from the durable operation, polling
`GET /v1/email/operations/{id}` with the bounded backoff archive rows use
before reading the census back. Success is quiet. A failed run, an unreadable
status, a `failed` row and an `uncertain` outcome all restore the row with an
actionable error and offer what remains: try again, Report spam, or Keep. A
`still_sending` row says so and offers Report spam; a `reported_spam` row
offers Not spam; Keep is reversible. A bulk conversation whose thread
projection carries a `subscription` block shows the same Unsubscribe action
beside its sender and opens the same confirmation with one row; each surface
presents only the confirmation it opened.

A conversation the server flags as suspected spam (ADR-0165) carries a
*Suspected spam* tag in its row and in its detail. The detail explains that
nothing has changed in Gmail and offers Report spam and Not spam; Not spam
posts `POST /v1/email/threads/{id}/spam-flag` and writes nothing to Gmail.
Every Inbox conversation also offers Report spam in its thread actions. Report
spam posts `POST /v1/email/threads/{id}/spam` with Archive's optimistic
handling: the row leaves at once, the reading pane advances, and a failed,
uncertain or unreadable outcome restores the row with an actionable error. A
reported conversation reads *Reported as spam*, offers Not spam, and cannot be
moved back with the Archive checkbox. Without the account's `spam_supported`
none of these actions appear, and a missing route never falls back to Archive.
The `--ui-testing-email-suspected-spam` fixture serves a flagged conversation
for the `testSuspectedSpamNotSpamClearsTheFlag` and
`testSuspectedSpamReportSpamRemovesTheConversation` journeys, which the native
bridge runs beside the Subscriptions journeys.

Run `uv run pytest tests/native/test_email_unsubscribe_native_m31.py -q` for the
two executable native unsubscribe gate checks. This integration-marked bridge runs
the real `EmailSubscriptionModelTests`, `EmailSubscriptionsViewModelTests` and
`EmailSubscriptionViewStructureTests` Swift suites, plus the named spam cases
in `EmailArchiveModelTests` and `EmailViewModelTests`, and verifies each case
reported passing. It also runs the Subscriptions and spam journeys on Mac,
iPhone and iPad, the Mac ones inside the local Tart VM as for the Email checks
above. It needs full Xcode and both simulator families but no database or live
mailbox, and an unavailable Apple lane is skipped by pytest and remains an
unpassed active gate in the gate report.

## Approval feedback and deadline outcomes

Approval cards retain the first stored resolution when an older pending read
arrives. A resolution event, or a card disappearing from the pending list,
refreshes the stored decision across devices. After a successful decision the
client reads the run state, displaying a completed or failed outcome instead of
leaving a stale wait. Reads cannot update a different selected conversation or
connection. Pending approvals load only for a selected conversation; a late refresh
after starting a new conversation cannot fetch account-wide cards.
Historical cancellation events whose reason is `deadline` show the
same actionable deadline explanation as new failed runs (ADR-0209). These locally
reconstructed failures carry no diagnostic reference; authoritative server failures
retain their validated references.
