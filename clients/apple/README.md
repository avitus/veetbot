# Veetbot for Apple platforms

This directory contains the native SwiftUI client for iOS 27+ and macOS 26+
(ADR-0211; macOS 27 becomes the floor once hosted CI can run it).
It is a transport-only client of the public `/v1` HTTP API; the shared core
remains authoritative for sessions, runs, approvals, events, and artifacts.

Open `Veetbot.xcodeproj` in a full Xcode installation and select an iOS or macOS
destination. The tracked project names the owner's development team; another
developer selects the `Veetbot` target before the first signed build, opens
Signing & Capabilities, and chooses their own team. The target has
no third-party dependencies. On first launch, enter an HTTPS API base URL and a
static bearer token. The base URL is stored as a preference; the token is stored
only in Keychain.

Saving a connection binds the Keychain item to the server URL. Each client uses
the bearer it started with. Replacing or forgetting the Chat connection stops
its old client from sending follow-up requests.

On subsequent launches, Chat appears immediately while saved credentials and
conversation history load. Settings appears only after startup determines that
the connection is missing or cannot be restored. Sending and attaching files
remain disabled until the connection is ready, including file drops into the
composer; drafts can be typed while it loads. Settings is also available from
the Mac window toolbar (the sidebar's bottom row in Email) and from the More
menu on iPhone and iPad.

After a connection is configured, the application delegate requests notification
permission and registers with APNs. A client-minted installation identifier is
stored once in the local, nonsynchronizing Data Protection Keychain beside the
bearer credential; APNs tokens are uploaded to the feature-gated `/v1/devices`
surface on launch and whenever Apple rotates them. Forgetting the connection
stops chat immediately and attempts device revocation and cancellation of
any known open browser sign-in before deleting the local bearer. A login
removal that already started cancellation can finish on the original
connection. If the app quits during cleanup or cancellation fails, reconnect
to the original server, check Website access and remove any unwanted login.
If device revocation fails, Forget still deletes the saved token
and reports the error. Check the device on the original server and retry
revocation if necessary. A server release
without the device routes is detected as an older compatible server and does not
prevent normal conversation use.

Notification payloads contain identifiers and a closed status vocabulary, never
conversation content. Tapping a notification restores the authoritative
transcript, attaches to the payload's exact run, and focuses the referenced
approval or question. The client does not persist a notification inbox. Before a
physical-device push can work, the application identifier must have the push
capability enabled and its provisioning profiles regenerated in the Apple
Developer portal; the tracked project cannot perform those owner actions.
The shared Xcode target selects platform-specific entitlement files: iOS uses
`aps-environment`, while macOS uses `com.apple.developer.aps-environment`.
The generated application property list declares
`ITSAppUsesNonExemptEncryption=NO`: the client uses platform-provided HTTPS and
Keychain protection and implements no non-exempt encryption. Reassess that
declaration before adding a custom or third-party cryptographic implementation.

Scheduled conversations show a New report dot until their completed result has
been read. Opening a visible, fully loaded report acknowledges it through the
shared notification receipt even if its activity stream is still replaying.
The client reads run status before loading every transcript page, so a run
that completes during loading cannot acknowledge an unseen final result.
Hidden conversations, running results and failed transcript loads do not count
as read; other devices pick up the receipt on their next notification sync.
Returning to Chat from Email, or to the app from the background, makes the
transcript count as viewed again. Those `onChange` handlers take the changed
mode, scene phase, window state or covering sheet from the action's `newValue`
parameter rather than from the environment the closure captured.

Files can be attached to a chat message (ADR-0120). On Mac and iPad, drop files
anywhere on the conversation or on the message field; plain text dropped on the
field is still inserted as text. The paperclip beside the field opens Files on
every device and, on iOS, the photo library, which needs no photo permission.
Each file uploads as soon as it is added and shows its progress; a failed upload
can be retried or removed, and a message may be attachments alone. Raster images other
than small PNG, GIF, and WebP files are re-encoded as JPEG with a 2000-pixel
long edge before upload, which removes their location metadata. SVGs from Files
or drag and drop keep their original bytes and filename and are sent as file
references, subject to the same 32 MiB upload limit. The server includes UTF-8
SVG source in the model context as untrusted text, within the text-attachment
budget; it does not rasterize SVGs for model vision. A server
without the upload route shows each file as not accepted, and an answer to a
clarifying question stays text: staged files wait for the next message. The
same holds for a follow-up sent while a run is working, which joins that run
when the server allows it (ADR-0324; see `docs/apple-client.md`).

A file the agent exports arrives as a button under its answer and opens the
artifact viewer with a preview and Download (ADR-0122). On Mac, the viewer uses
one full-width document area, a filename header, and a fixed Close/Download footer.
Files without a supported preview, including SVGs the image decoder cannot render,
show a centered explanation while Download remains available. Export failures
appear in an alert. Every finished message
has Copy, which writes formatted text (RTF and HTML, plus plain text without
Markdown symbols), and Select Text, which opens the message in a native text view
where any range can be selected.

On Mac, clicking a reel progress link in a finished reply opens the editing
job in Activity. After hiding the panel, click the same link to reopen it
and see the current stage, completed steps and any verified preview.

Settings shows one group at a time — Connection, Models, Website access, MCP
servers, Integration keys, Notifications, Appearance, SMS integration (iOS), Folder access (Mac) and
Data & privacy —
from a sidebar on Mac and iPad and a list on iPhone. The A2 Settings components
share page headers, status counts, rows, fields and edit sheets. The Connection
page owns Connect or Update Connection. Device-local text-size and font-style controls save
automatically and apply immediately throughout the client.

On the Mac, **Folder access** shares up to eight folders with Veetbot.
**Choose folder…** adds one with Read access. The menu beside its path sets
Read, Write or Admin, or removes access. Read lists the folder and sends file
contents to your chat. Write adds creating and replacing files. Admin adds
creating folders, moving items and permanently deleting files or empty
folders, with approval. Each selection includes its subfolders. Keep the app
open and connected; **Retry device registration** appears while the server has
not recorded this Mac's current folders.

Website access and MCP servers put **Needs attention** before **Ready**. Counts
come from the server's reported states. A ready row does not guarantee that a
remote service will accept the next request. Expand a row for details and
management actions. A built-in server that supports sign-in renewal still
requires confirmation before sign-in starts. **Add website** offers local and
remote sign-in. The new-chat default, the website used by the current chat
and task approvals remain separate. Expand an integration key to copy its
reference, replace it or delete it. Saved key values cannot be read back.

The Models page reads
and writes the server's `/v1/settings/models` resource (scopes `settings.read`
and `settings.write`): a chat model and reasoning effort, and a memory-formation
model and effort limited to the combinations the server offers. Each picker change
saves the whole state at once against the version it read; a concurrent change
elsewhere reloads the server's values, any other failure reverts the pickers, and
a server without the resource hides them. On macOS, configured
clients use a separate settings window that resizes in both dimensions and
remembers its frame. The main and settings windows persist their sizes and
positions independently; system text sizing remains the default.
On Mac, sheets open at readable widths: 1000 points for Persona, 600 for email
draft history and send review, 560 for call results and 540 for email learning.
On compact iOS layouts, the sidebar exposes Memory, Schedules, Persona, and
Settings in an accessible More menu. Regular-width iPad puts global utilities
in the active mode’s top-right More menu, also including People.
Below search and New chat, a collapsible Recent section lists the five most
recently active chats, including those inside closed folders; a schedule with
two or more sessions collapses into one row in the Scheduled section
(ADR-0113). In Memory, the flag toggle shows memories that need review, and a
memory's Review menu marks it reviewed, not true, or not relevant here, or
deletes it after a confirmation (ADR-0117), or, since ADR-0224, replaces its
wording with yours (Fix the wording on a memory that asks "Is this right?",
Edit wording on any memory) and shows where it came from.
The mode shell has three modes, Cockpit · Chat · Email; Cockpit's board, the
Notifications group (devices and Send test), the System, Light or Dark theme,
Clear local cache, in-app schedule creation (ADR-0225), toasts and the A2
design tokens (`AppTheme.swift`, `VeetType.swift`) are described in
`docs/apple-client.md`.

Website Access creates and lists dedicated browser profiles from one Website URL.
Enter a homepage such as `example.com` or a full login link such as
`https://www.example.com/login?next=%2Fhome`. HTTPS is added when omitted. The app
derives the primary allowed origin and opens the full URL in the isolated browser.
The isolated browser automatically loads the site's public HTTPS scripts,
styles, images, fonts, APIs, and embedded verification frames, including those
hosted on CDNs. No additional domain configuration is required, including for
existing profiles. Top-level navigation remains scoped to the profile's website
origins, and private-network access is blocked. By default the app signs in on
this device: it opens the website in a private sign-in window that Veetbot
does not read or keep, the user signs in there, and after I'm signed in the
app hands only that website's session to Veetbot's isolated browser service,
once, and clears the window. The window cannot be closed while the sign-in is
being checked; if it closes anyway, the sign-in stops, nothing is chosen for
new chats, and a website login the window created is removed. Passkeys and
sign-in through another website's identity provider do not work in that
window. Sign in again on a profile row reopens the sign-in the way that login
last began (ADR-0297): the same window, or the remote browser for a login last
signed in there, with Use this device beside it. In the window, if a remote sign-in is still open for that profile, the
device sign-in cancels it and the app forgets its link, so Start over cannot
remove the signed-in profile. Use Veetbot's remote
browser remains available, and the sign-in window offers it when a new
website's sign-in cannot start on this device: the app opens the
server-provided isolated login ceremony only after a separate Continue in web
browser action, where the user enters website credentials directly. In either mode, usernames, passwords, cookies,
and browser storage never pass through chat, the Veetbot API, or the agent.
For a saved Kindle login, choose **Remember on this device** before signing
in. The page reloads and the app keeps Amazon website data in a separate
WebKit store, even if you cancel. When asked again, check the account and
tap **I'm signed in** if Amazon still recognizes you. **Forget on this device**
in the sign-in window or Website Access clears that local copy. The hosted login
remains available until you remove it in Website Access.

Selecting a ready profile binds only its opaque UUID to newly created
conversations.
Veetbot reuses the encrypted browser session across runs while the website
accepts it. There is no fixed reauthentication interval: expiration, logout, or
a site's MFA/CAPTCHA challenge requires user sign-in again. The five-minute
ceremony limit applies only to the interactive login window. Website passwords
are not stored for automatic sign-in.
The saved selection is revalidated against the current principal when the
bearer credential changes and when the app reconnects after launch; missing or
non-ready profiles are cleared before another conversation can use them. If the
platform rejects the browser handoff, the app cancels the ceremony and removes
the unused profile. Start over provides the same recovery for a closed,
reloaded, or expired one-time link. The installed version and build number are
shown under Data & privacy; this recovery release is 0.1.1 (2).

A `browser.act` approval card names the action, the element and the page,
and shows the website's own text in quotes, labelled as coming from the
website. When the server offers it, Allow all actions for this task lets Veetbot act
inside that site scope without asking again, for up to thirty minutes and
two hundred actions. A banner above the composer counts them, and Stop ends
the permission at once; Website Access lists active permissions in a compact
Task permissions row whose menu stops each one. Passwords, payments,
purchases, account changes and messages still ask every time. The card shows the
site scope, limits and exceptions before the task permission is selected. When
the server instead offers one approval for the request (ADR-0302), the card
leads with Allow for this request beside Allow once and Deny. A generic
approval card makes the same offer, beside Approve once and Deny, for the
scripts of a request (ADR-0342) and for changes to one saved job (ADR-0344).

When automatic Email processing reaches its budget, the sidebar shows a compact
pause reason, the next check time, and Check again. Details expands the daily and
rolling-month spending, pending costs, and next batch allowance, rounded to cents.
Cached mail and editing remain available; opening Details does not submit work
or change the existing automatic retry schedule.

In Email feedback, **This kind of content** offers the topics identified on the
selected thread. Choose a topic before marking it Important or Less important;
the confirmation names that topic and offers Undo. If no topics are available,
the view explains that feedback can still apply to **This thread**. Older
servers that omit topics remain readable. Missing or unsupported feedback
targets return selection guidance without echoing private content.

The source is organized into `Models`, `Networking`, `Streaming`, `Store`,
`ViewModels`, and `Views`. A Swift package builds the shared source and hosts its
wire, transport, reducer, SSE, and local-history tests:

```bash
scripts/run_apple_ui_macos_vm.sh make test-apple
scripts/run_apple_ui_macos_vm.sh make test-apple-ios-package
scripts/run_apple_ui_macos_vm.sh /bin/sh -c 'make test-apple-ui-macos && make test-apple-ui-ios'
```

Run these commands from the repository root. The script starts the local
Apple VM and runs each command inside it.
`make test-apple-ios-package` runs four Swift Testing suites on an iPhone
simulator. It covers Return, Command-Return, marked text, settings layout,
device sign-in and Markdown rendering. The first iPhone UI shard also runs
this target in CI. The test targets require full Xcode so a
Command Line Tools build cannot be mistaken for an executed Swift Testing run.
`make test-apple-ui-ios` selects available iPhone and iPad simulators and exercises
opening and switching durable historical transcripts and starting a new
conversation, and the `--ui-testing-folders` journeys file, rename, accept and
decline conversation folders while the default fixture proves an older server
stays flat. Its launch fixture is debug-only, suppresses notification
authorization, and uses an isolated in-process transport, so it needs no server
or credential. Run `make test-apple-ui-macos` only inside a guest or on CI
because it drives the active desktop. Either platform target runs alone when only one
platform family changed. Each simulator is a device on the newest iOS runtime that
offers one, ties broken by udid. The iPhone pick skips the foldable iPhone Duo
by its device type, so a renamed Duo is skipped too, and the pick is a standard
iPhone: the iOS 27.1 runtime offers only the Duo, so it falls to iOS 27.0.
Each UI case sets its launch arguments and environment before calling
`app.launch()` once. Terminate and relaunch only in a case that tests
relaunch behavior.
Every Mac case also launches with `-ApplePersistenceIgnoreState YES`. XCTest
ends the app without quitting it, so AppKit would otherwise restore the window
list the previous launch saved; an empty list leaves the app with no window.
The main window's saved size is the app's own preference and still persists.
AppKit reads launch arguments as `-key value` pairs, so the pair comes before
the bare `--ui-testing-*` flags: a flag ahead of it would take the key as its
value, and AppKit would open the leftover `YES` as a document instead of a
window. Under the fixture the composer also turns off Writing Tools, whose
macOS 27 affordance window otherwise floats over the controls the cases click.
The keyboard-dismissal case holds its fake submission pending until teardown,
so a slow accessibility query cannot consume the response-delay window.
The adjacent-folders case measures the two list rows that hold the folders and
requires them to touch. The space between the labels inside depends on the
system's row and label heights, which differ between macOS releases: 16 points
on the hosted macOS 26.6.2 runner and 13.5 on macOS 27, against 26.5 on
macOS 27 once each folder sits in a section of its own.

The simulator runs pass `-collect-test-diagnostics never`. Under Xcode 27
xcodebuild ended both hosted simulator runs with `simctl diagnose
--timeout=600`: the iPad run after one failure, and the iPhone run after none,
only its standing skipped case. On the hosted image that collection prints
nothing, times out after its 600 seconds, and yields no diagnostics, while
CircleCI ends a step after ten minutes without output, so the job died before
xcodebuild could name the failing case. The result bundle still holds each
failure, its screenshot, and the element tree.

`make test-apple-ui-ios` boots both simulators to completion, concurrently with
`xcrun simctl bootstatus -b`, before it starts the two runs. Xcode 27.0's
xcodebuild installs `com.veetbot.apple.UITests.xctrunner` about four seconds
into a boot it starts itself, without waiting for SpringBoard. One cold boot has
SpringBoard up by then. Two at once delayed it to about seven seconds on the
owner's Mac, so SpringBoard started after the install, logged "Cannot launch
application scene … while it's application is being updated" for each of its
launch retries, and xcodebuild exited 65 with `Busy ("Application failed
preflight checks")` before any case ran. Separate copies of the test products
failed the same way, so the shared `.xctestproducts` is not the cause, and a
staggered second start only hides the race. Read the refusal from the
simulator's own log with `xcrun simctl spawn <udid> log show --predicate
'process == "SpringBoard"'`. A simulator whose data migration failed ends
`bootstatus` within a second or two with "Data Migration Failed" and exit 0, so
for a boot that does not report "Finished" the target waits until `notifyutil -g
com.apple.springboard.finishedstartup` holds SpringBoard's process id, and says
so; `xcrun simctl erase <udid>` repairs such a simulator. Simulators the target
booted are shut down when it ends, as xcodebuild did when it booted them; one
that was already open stays open.
The iOS navigation helper selects the rendered compact sidebar or regular-width
Chat toolbar menu, then opens More with one window-anchored touch at its
observed centre after its frame settles, rejecting empty, infinite, or
out-of-window geometry. On the hosted iPhone 17 / iOS 27.0 runner, XCTest can
report the visible button as unhittable or throw while evaluating hittability.
The requested menu item must appear after the touch; geometry alone never
counts as successful activation. The Persona journey still requires the
unsaved voice text to survive switching sections. The briefing rendering check
requires the closing line’s complete bounds inside the window, below the top
bar and above the composer. Static Markdown text can lack an XCTest hit point
on iPad while visibly drawn; that check measures visibility rather than tap
capability and still scrolls when the line is outside the visible transcript.
The cases tap an overflow-menu item at its centre rather than as an element,
after requiring it to exist and be hittable. On the iOS 27.0 iPad simulator
XCUITest's element tap on the menu's first item is swallowed and the menu stays
open, while a touch anywhere on the item activates it. A touch that lands while
the menu is still opening is dropped as well, so the helper waits for the item's
frame to stop changing, and taps again, up to three times, until the menu closes.
The email cases allow twenty seconds for a Gmail archive outcome: the fixture
holds the operation pending for four thread reads and the client polls once a
second, so the outcome takes three seconds on an idle host and more beside a
second simulator.

The People accessibility audit uses the app's Large text preference on Mac and
the largest accessibility Dynamic Type category on iPhone and iPad. The Mac
debug fixture reads `VEETBOT_UI_TEST_TEXT_SIZE` into isolated appearance defaults,
leaving the owner's preferences untouched and avoiding positional AppKit launch
arguments. UIKit's content-size launch preference is restricted to the iOS test
targets.
Person-profile empty states use primary text contrast so missing history and
coverage remain readable at enlarged text sizes.
On Mac, People sheets open at readable widths: 600 points for short editors and
760 points for the import history, source conversations, and identity repair.

On Mac, Memory's People collection is a split view whose directory selects the
person the second column shows. Each row is a button that carries the selected
trait. Its earlier navigation links stopped responding after the first choice
once the directory was longer than its column, so the first profile stayed
open; `testMemoryPeopleShowsEachChosenPerson` reproduces this with the
`--ui-testing-people-directory` fixture, which pages 72 people at the client's
limit of 50. `PeopleDetailView` keys its state to the person, because SwiftUI
keeps a view's state when a column shows it again for someone else. The
column's placeholder has a zero minimum height: a column that cannot shrink
made the split view grow to the directory's length and pushed its first rows
above the sheet. Related people open in place, and a fact's evidence opens in
a sheet, since the column has no way back.

The person profile is one scrolling column at a readable width on every
platform: a header with initials, name, relationship to the owner, main
address and actions, then cards for names and contact details, relationships,
a history timeline, open threads, facts and evidence, and Manage person.
Sections with nothing recorded collapse into one note. Its palette in
`PeopleProfileComponents.swift` draws on the A2 tokens (`AppTheme`): teal text
for links and actions, amber for what waits on the owner and red for removals,
on paper and surface, in both appearances. At accessibility sizes the header stacks, row symbols drop out,
and buttons use rounded rectangles so a wrapped label is not clipped.

SwiftData stores local history behind the `SessionHistoryStore` contract. The
record carries the optional server-assigned folder and schedule identifiers as
optional attributes added by automatic lightweight migration. If the SwiftData
container cannot be opened, the app logs the failure and keeps history in
memory for that launch (ADR-0211). The store is never authoritative server
state: the app reconciles it from the paginated server session index on
connect, foreground entry, and a periodic poll. The row action is `Delete Everywhere`: it deletes the authoritative
session first and removes local state only after the server succeeds. Active
runs must be stopped before their session can be deleted.

Selecting a conversation reads its complete, paginated durable message
transcript from the shared core before attaching to the active or latest run.
The client uses persisted session sequences to prevent the latest run's replay
from duplicating messages already restored from the transcript.

Adjacent terminal tool calls share one compact, expandable summary, including
alternating tools or Gmail accounts and mixed successful/failed outcomes. The
summary shows total calls and outcome counts together and uses the highest risk.
Expanding reveals every exact tool name, status, argument, result, and individual
risk. Messages, unknown names, pending approvals, unfinished calls, policy
denials, and uncertain outcomes remain separate; a call the owner denied at its
approval joins the summary as denied. Error results are counted as failed, including when the
wire event says completed; corrected retries retain their specific status.
On iOS, tapping Send or pressing Return immediately clears the submitted draft
and dismisses the software keyboard, before waiting for the server. A persistent
activity row above the composer shows **Sending…** during submission, then
**Working…** or **Reasoning…** while the accepted run is active, even when the
transcript is scrolled away from the bottom. The indicator clears when work ends
or needs input. While an approval or question is docked above it, the row keeps
its height with nothing to show, so the card does not move as the indicator comes
and goes. A failed submission restores the draft if the composer is still
empty, without overwriting newer text. A delayed success does not dismiss a
keyboard reopened to write the next message.

The Command Line Tools-only Swift installation can compile the package but may
not include a functioning Apple test-bundle runner. Use full Xcode to execute
the Swift Testing suite when `swift test` builds without discovering tests.

People identity-evidence paging retains the final fetched page and stops when a
server cursor repeats. If saving during Review & Send makes a draft stale, the
composer asks the owner to refresh the thread and review the draft again.
Failed or cancelled draft operations show an error beside the reply action even
before the first draft exists; existing drafts and edits remain available.
