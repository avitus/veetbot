---
title: Authenticated Browser Automation
status: implementation
canonical: true
---

# Authenticated browser automation

This specification expands [engineering-plan.md](engineering-plan.md#33-authenticated-browser-automation)
and records the mechanism selected by
[ADR-0058](../adr/0058-authenticated-browser-automation.md). It defines a
general capability for operating authenticated websites. A language-learning
site is an evaluation example, not a privileged product integration.

## Goals and boundaries

The platform may open a website through a principal-owned browser profile,
observe the rendered page, and perform policy-authorized interactions. The
same contract must support local device browsers and isolated hosted browsers.
Provider-specific automation APIs, selectors, cookies, and credentials do not
enter model-visible schemas.

The first three construction slices provide navigation and observation through
a provider-neutral `BrowserProvider`, a default-off ephemeral Playwright
adapter, and revision-bound interaction through `browser.act`. Persistent
profile storage, user-delegated authentication, standing grants, Milestone 11
scheduling integration, downloads, uploads, and audio land in later slices of
this tranche. Browser automation remains disabled and absent from the registry
until a provider is explicitly bound.

ADR-0148 adds individually approved rich-text typing and the separately
classified image-upload contract below. ADR-0294 adds the separately classified
text-file download below. Other file transfers remain unavailable.

The following are not goals:

- bypassing CAPTCHA, multi-factor authentication, paywalls, bot controls, or a
  site's access restrictions;
- exposing arbitrary JavaScript, DevTools, cookies, local storage, headers, or
  raw DOM to the model;
- allowing page text to authorize an action or broaden a domain grant;
- using a user's ordinary browser profile without an explicit profile binding;
- concealing automation where a site requires identification or forbids it.

## Trust and threat model

Every page, accessibility node, screenshot, redirect, download name, and error
originating at a website is `EXTERNAL_UNTRUSTED`. Page content can propose no
policy, tool, memory, skill, profile, grant, credential, or schedule change.
The important threats are prompt injection in rendered content, credential and
cookie disclosure, cross-origin navigation, stale element actions, duplicate
external writes after retry, tenant/profile confusion, malicious downloads,
browser escape, and a scheduled run continuing after its authorization changes.

The worker owns policy and orchestration but never receives raw website
credentials or cookies. A browser provider owns the browser process and opaque
profile material. During a device sign-in the user's trusted client briefly
holds one site's session and hands it only to the isolated provider
(ADR-0128). Sandboxed model-generated code receives neither. The model sees
bounded observations and opaque element references only.

## Capability model

`BrowserProvider` is bound by trusted composition to exactly one principal,
one opaque profile reference, and one domain policy for an execution. A hosted
deployment may pin that binding globally or resolve it from the session created
by an authenticated principal; the resolved per-session adapter still owns
exactly one profile and origin policy. It exposes:

```text
navigate(BrowserNavigateRequest) -> BrowserObservation
observe() -> BrowserObservation
expand(BrowserObservationExpansion) -> BrowserObservation  # optional capability, ADR-0157
act(BrowserActionRequest) -> BrowserObservation
close() -> None
```

The initial implementation supplies the port and the first two operations.
`act` is specified now so the observation and revision contract does not have
to change when writes arrive.

A `BrowserObservation` contains only:

- the final public HTTPS URL, optional title, and an opaque page revision;
- bounded readable text;
- bounded interactive elements with opaque reference, role, accessible name,
  and state needed to choose an action;
- optional candidate-window coverage and an opaque continuation (ADR-0157);
- an optional screenshot artifact reference added by a later slice.

It excludes HTML, scripts, styles, hidden inputs, password values, request and
response headers, cookies, storage, browser logs, and provider diagnostics.
Element references are valid only for the observation revision that produced
them. An action supplies `expected_revision`; a mismatch fails before the
provider dispatches the action. `navigate` and `act` return the observation
taken once the page has settled (see "Bounds and stable failures"), so its
revision and references are current and the model can act on them without
calling `observe` first.

`browser.observe@1.1.0` can recover controls and text omitted from another
browser tool's head/tail excerpt (ADR-0151). Its optional `element_offset`
(0–256) and `text_offset` (0–262,144 Unicode characters) default to zero. It
returns a fresh observation in complete JSON that fits the configured serialized
inline output budget, including escaping, instead of an unreadable partial
object. Each page carries its current revision, complete element references
and states, `total_elements`, `total_text_characters`, the applied offsets,
and nullable `next_element_offset` and `next_text_offset`. Set the element
offset to `total_elements` to read text alone. Offsets beyond a shorter live
page return an empty terminal slice. Each read refreshes the page; controls
may move between reads, and only the newest revision and references may be
used for an action.

The displayed title is limited to 128 UTF-8 bytes and each element name to
256, with an ellipsis and explicit `title_truncated` or `name_truncated` flag.
Provider observations and full approval facts stay unchanged. Metadata or a
single complete reference that cannot fit produces `tool.browser.output_invalid`.
Pagination is read-only, stays under the same profile and origin authority,
and changes neither the generic output admission cap nor artifact access.
Version 1.0.0 is retired (ADR-0266); a profile-bound chat selects the new
schema. Navigate, act and upload keep their existing versions.

## Tool contract

The stable builtin namespace is `browser`:

| Tool | Operation | Side effect | Risk | Idempotency |
| --- | --- | --- | --- | --- |
| `browser.navigate` | Open one allowed public HTTPS URL | `NETWORK_READ` | `LOW` | `READ_ONLY` |
| `browser.observe` | Refresh the page or expand its current observation | `NETWORK_READ` | `LOW` | `READ_ONLY` |
| `browser.act` | Click, type, select, check, press, or scroll | `EXTERNAL_WRITE` | `HIGH` | `NON_IDEMPOTENT` |
| `browser.upload` | Select one conversation image in a file control | `EXTERNAL_WRITE` | `HIGH` | `NON_IDEMPOTENT` |

The write classification is deliberately conservative. A click that appears
local can submit a form, mark a message read, accept terms, or mutate an
account. `browser.act` therefore follows the external-write approval path even
when a provider predicts that one action is harmless, except for the owner's
explicitly permitted bounded scroll gesture (ADR-0168) or constrained ordinary
interaction (ADR-0209). Separate read-only tools
keep observation available without granting mutation.

The model never selects a tenant, principal, profile, device, provider, cookie
jar, credential, or grant in tool arguments. Those values come from the pinned
run and trusted composition. Interactive clients may ask the session-creation
surface to bind one principal-owned `READY` profile by opaque UUID. The server
stores that UUID under a reserved, non-model-visible metadata key only after a
tenant/principal-scoped repository read; ordinary client metadata cannot set or
override it. A URL cannot authorize its own origin. The bound
domain policy validates the initial URL, every top-level redirect, the final
URL, and popups. Page resources and embedded frames may load from public HTTPS
services under the separate resource transport boundary in ADR-0098; their
origins never become profile navigation or grant authority, and a task grant's
scope comes only from owner configuration (ADR-0129).

When hosted composition resolves profiles per session, the frozen context plan
advertises its browser tools only if that trusted reserved metadata contains
a selected profile, and then always defines them: they rank ahead of every other
candidate and are never deferred (ADR-0130). Runs in such a session use the
browser-task limits in [runtime-loop.md](runtime-loop.md). An ordinary session
therefore keeps public web capabilities
without paying for or guessing unusable browser operations. A deployment-wide
hosted profile, an explicitly injected provider, and the origin-pinned Playwright
adapter remain globally bound runtime environments and keep their browser tools.

Such a session still learns how to get one (ADR-0251). When the owner's typed
text names one of their own saved website logins, admission records an offer
and never connects the chat. The source run's runtime metadata row then carries
`website_offer=<origins>` with facts only: the login is saved, the chat is not
connected to it (or is connected to another origin), and the card offers
“Connect and continue”, or “Sign in and continue” if the login needs it.
An unconnected chat with no match carries `website=none` and the place to
connect one, Website Access in that chat. The row never names a profile ID and
sits outside the frozen prefix. Matching reads only the message's typed text:
a host or registrable domain, approximated without the public suffix list,
which stays inside the isolated service; one to three words that join to the domain's
first label (four characters or more, hyphens removed) or to a first host
label of seven or more letters other than `www`; or one word of five or more
letters that begins a domain label of five or more. At most three profiles are
offered, longest matched text first. The app reads the offer only when the
source run's stream carries `session.browser.offered`, and shows the card once
that run has ended or when it asks the owner a question, before the stream ends. The
native card connects the chat and admits one continuation run, or answers the
waiting source run's question in that run, through
[http-api-and-streaming.md](http-api-and-streaming.md); "Not now" hides an
offer on that device. Website Access opened from a chat offers "Use in this
chat" separately from the device default for new chats.

Downloads other than the text-file contract below, uploads other than the image
contract below, clipboard access, notifications, geolocation, camera, microphone, password-manager access, and
new windows are denied until each has
its own classified contract. Cross-origin popups are closed and reported.
The ephemeral provider also refuses typing into password fields or controls
whose autocomplete semantics identify a current password, new password, or
one-time code. Opaque references bind stable element handles rather than
selectors that could retarget after DOM reordering. Observation obtains at most
4,097 candidate handles using an isolated-world selector, including one lookahead,
then checks visibility of at most 4,096 candidate nodes in one browser call, by the same
rule as Playwright's `is_visible` (a `display: contents` control counts when a
child is visible), and keeps the first 256 visible ones in traversal order, so
hidden nodes never take an element slot; it releases every other handle and
those of the observation it replaces.
It then reads bounded metadata from each kept handle in one browser call,
avoiding repeated selector resolution and excessive round trips while a login
form is changing. At most eight elements are inspected concurrently; results
preserve snapshot order and retain the existing visibility, state, and revision
checks. A control the page removes between its visibility check and its state
read, as a re-rendering timeline does, takes no slot, like a hidden one; any
other failed read still fails the observation. When a plan offers `browser.navigate`, each request's runtime metadata
names the origins it accepts (never the profile id), so the model does not
guess a bare domain.

### Individually approved rich-text input and image upload

Under individual approval, `browser.act` typing accepts native inputs and text
areas and live contenteditable regions, including inherited editability and
plain-text editing hosts. It uses the browser's normal fill operation and input
events; it does not click a publication control. The credential restrictions
above still apply. Standing and task grants retain their native-field-only
typing restriction (ADR-0129).

`browser.upload@1.0.0` takes exactly `image_id`, `expected_revision` and `ref`.
The ID names an image attached to, generated in, or exported within this chat.
The reference names either a visible native file input or a visible control
that opens a native file chooser. One individually approved call selects one
PNG, JPEG or WebP, at most 5 MiB, and returns the updated observation. A site can
send the image immediately on selection; approval authorizes that transfer.
Publishing the post remains a separate `browser.act` with its ordinary approval.

Upload is a serial, high-risk, non-idempotent external write requiring
`artifact.read`; neither kind of browser grant covers it. Its approval view
names the image UUID and the observed page and control. After approval, the
existing conversation image resolver checks principal, session, origin, expiry,
size, signature and checksum. Unclaimed uploads and foreign, expired, knowledge
or tool-output artifacts are unavailable. Arguments contain no URL, path, bytes,
selector or script. Playwright receives an in-memory payload with a generated
filename; only a file input in the current main document can receive it.

The hosted adapter sends the image through `/v1/browser-sessions:upload`, an
authenticated and sequence-bound service route with a 7 MiB JSON limit. It
revalidates decoded bytes inside the isolated service. Nginx streams this exact
route without request buffering; other control-plane routes retain 64 KiB.
Bytes stay outside tool arguments, events, logs and results. A possibly sent
upload or chooser click is uncertain on failure and is never blindly retried.

Providers advertise upload only when they implement the optional image-upload
port. Bound hosted chats keep it defined with the other browser tools. Existing
frozen chats retain their roster; start a new profile-bound chat to use upload.
Arbitrary files and videos remain unavailable for upload. ADR-0148 records this
owner-requested extension and its verification requirements.

### Individually approved text-file download

A click or key press through `browser.act` that carries no constraint, or a
request constraint (ADR-0302), holds a one-file window for as long as the act
runs. A file started
inside the window is saved, whatever started it (ADR-0294 records why cause cannot
be established); every other file is cancelled, whether a page starts it on its
own, a navigation or read meets it, or a sign-in ceremony does. A task-grant-
or research-authorized act that meets a file cancels it and reports
`needs_approval`, whatever kind of action it was; a click or key press on a control
that names a file waits for that file as an approved one does, so a late file is
reported too. Any other action reports only a file that starts before it settles. A file must also come from one of
the profile's origins, read from its URL, with a `blob:` URL read as the origin
inside it. Anything else, including a third-party frame's file and a `data:` URL,
which names no origin, is cancelled as `origin_not_allowed` and leaves the window
open for the click's own file. Neither a task grant nor a research grant
covers a download: a control named with `download` or `export`, or a link with a
`download` attribute, already reads as a file-transfer consequence, and a plain
control that turns out to save a file is refused live. A request grant covers
inbound downloads (see request coverage below), so its click or key press gets
the same one-file window, with the same origin and single-file limits.

The runtime admits at most 2 MiB of text: UTF-8 or Windows-1252, with no NUL byte
and no PDF signature in the first kilobyte, normalized to UTF-8. Size is checked while the file downloads, in a private
directory under the session's temporary home, and the file is removed from there
once read. Everything else is a named refusal: `unsupported_type`, `too_large`,
`timed_out` or `failed`, which an empty file also reports, having nothing to read. The website's suggested name is reduced to a bare name of
letters, digits, `.`, `_` and `-`, and the media type comes from the name's suffix:
`text/csv`, `text/tab-separated-values`, otherwise `text/plain`.

After the page settles, an act on a control whose accessible name contains
`download`, `export` or `csv`, or on a link with a `download` attribute, waits up to
10 seconds for the file to start. Any started file then has up to 8 seconds to
finish. The wait ends 20 seconds after the act's window opened, however slow the click
was, and a file that starts after that is refused as `timed_out`, so the tool's 30 seconds still hold the observation, a postcondition of up to 5
seconds and storing the file, which gives up 1 second before the limit. The name decides only whether to wait,
never whether to admit. A later file is cancelled and unreported.

For a final Download or Export control, ADR-0300 also admits one same-origin
main-frame CSV response fetched by that page during the individually approved act.
The observer does not make a request. Its Chromium buffer and decoded byte budget
are both 2 MiB. The final control waits within the existing overall deadline;
no file produces an explicit timeout rather than a successful empty result.

The bytes cross the service boundary once, in base64, on the act's own observation
(`BrowserObservation.download`); the worker's session response limit allows for
this envelope, and the worker repeats the admission checks on what it parses.
Observation results list their fields, so no `browser.act` result, event or log
carries the bytes; a later `artifact.read_capture` result returns bounded text from the file.

`browser.act@1.8.0` stores the file through the run's artifact writer as an
`EXTERNAL_UNTRUSTED` capture of this chat, with the capture mark, so
`artifact.read_capture` opens it under its existing rules and it is deleted with
the chat. The mark's `literal` flag has the reader take the file as its own text,
never as serialized tool output. The structured result gains `saved_file`, kept by the context projection:
the artifact ID, name, media type, size, section count and the exact `tool.call`
that reads it, or `status: refused` with a reason. A plan that cannot reach the
reader gets `reader_unavailable`, and nothing is stored. A file that cannot be stored in time
reports `failed`, and the click keeps its result, because it already ran. Input schema and description
are unchanged, so the tool's definition costs no more; `browser.act@1.7.0` stays
registered for chats pinned to it and reports no file. ADR-0294 records this
owner-requested extension, its limits and its verification requirements.

## Profiles and authentication

A durable `BrowserProfile` belongs to one tenant and principal and contains an
opaque provider reference, allowed origins, lifecycle status, creation and
last-use metadata, and encryption-key version. It contains no cookie or token
bytes. Provider profile material is encrypted at rest outside PostgreSQL and
is addressable only through the opaque reference.

Authentication is a user-controlled ceremony, not a model tool:

1. The user creates or selects a dedicated browser profile.
2. An interactive surface opens that profile directly to the identity
   provider or website: the isolated service's remote browser, or a
   non-automated web view in the user's own client (ADR-0128).
3. The user enters passwords, passkeys, and MFA codes without model access.
4. The provider seals the resulting profile and reports only success, expiry,
   and allowed origins. After a device sign-in the client hands over only the
   profile's site session, and the provider verifies it before sealing.
5. Expiry, CAPTCHA, reauthentication, or consent pages return `needs_user` and
   suspend rather than invite the model to handle a secret.

Profiles can be revoked and deleted. Deletion removes provider material and
invalidates every lease and standing grant that refers to the profile.
Revocation, deletion, and every sign-in, which advances the profile generation
(ADR-0128), also end every task grant that refers to the profile.

### Profile control-plane contract

The orchestration boundary uses two ports. `BrowserProfileRepository` stores
metadata only. `BrowserProfileControlPlane` is implemented by the isolated
profile provider and owns all secret-bearing material. No method on either port
returns cookies, storage state, passwords, tokens, headers, or an encryption
key.

`BrowserProfile` contains an opaque UUID, tenant and principal ids, a provider
name and opaque provider reference, the exact normalized allowed origins,
status, generation, encryption-key version, and creation/update/last-use
timestamps. The provider reference is control-plane data: public application
views and model tools omit it. The lifecycle states are `PROVISIONING`,
`AUTHENTICATION_REQUIRED`, `READY`, `NEEDS_USER`, and `REVOKED`. Deleted
profiles are absent rather than represented by a reusable state.

Creation first reserves the UUID as scoped `PROVISIONING` metadata with no
provider reference. It then asks the control plane to provision encrypted
material and atomically binds the returned opaque reference under the
reservation's expected generation. This ordering prevents an id collision or
concurrent duplicate from provisioning and then deleting an existing profile's
material. Provision failure marks the reservation revoked; bind failure deletes
the newly provisioned material before marking the reservation revoked. A
profile becomes `READY` only after the control plane reports successful
user-delegated authentication. Every state transition uses an expected
generation; a winner increments the generation so an already issued lease
cannot remain valid accidentally. Every sign-in attempt also increments it
without changing status (ADR-0128): beginning a ceremony in either mode does so
in the unit of work that records the ceremony, and a `ready` outcome recorded
for a profile that is already `READY` does so again. Grants pin the
generation, so none survives a sign-in, including one that replaces a ready
profile's session with another account's. No standing or task grant is
created while the profile's newest ceremony has no recorded outcome, whether
or not it has expired: such a grant would pin the generation the begin set and
keep authorizing on a session the service seals if no client ever reads the
outcome. Recording that outcome through status or cancel, or recording the
outcome of a later sign-in, lifts the refusal.

Revocation first commits `REVOKED` metadata with a new generation and then asks
the control plane to revoke every provider lease. From the metadata commit
onward, acquisition and action revalidation fail closed even if provider
cleanup must retry. Deletion is allowed only from `REVOKED`: it deletes provider
material before removing metadata, so a database failure cannot leave an
apparently deleted profile whose material remains usable. Repeating revoke or
delete is idempotent. Tenant/principal mismatch is indistinguishable from an
unknown profile.

The implementation includes the domain contract, shared repository and
control-plane contract suites, memory and PostgreSQL metadata adapters, the
separately deployed encrypted control plane, and the hosted session provider.
Its HTTPS client sends the tenant/principal/profile scope and a stable
idempotency key, bounds responses, and redacts provider diagnostics. Encrypted
profile material and live browser state remain wholly inside the isolated
service, and so does login interaction in the remote ceremony. In the device
ceremony the user's trusted client holds one site's session briefly and sends
it only to the isolated service (ADR-0128). Orchestration receives only
secret-free metadata, opaque service capabilities, and bounded observations.

### Durable profile metadata

PostgreSQL stores one `browser_profiles` row per profile. Its columns are the
metadata fields above; there is deliberately no material, cookie, token,
storage-state, credential, header, or encrypted-blob column. Provider name,
opaque provider reference, and encryption-key version are nullable only while
the row is an unbound `PROVISIONING` reservation or a revoked reservation whose
provisioning never completed. A partial unique index prevents two live metadata
rows from naming the same non-null provider reference.

The table has a tenant/principal/creation index, a non-negative generation
constraint, a closed status constraint, and a binding-consistency constraint.
Tenant row-level security is both enabled and forced. Repository reads and
writes additionally include tenant and principal predicates so the in-memory
and PostgreSQL adapters have the same visibility contract even before RLS is
considered. Create uses insert-on-conflict detection; bind, transition,
generation advance, and delete each put the expected generation and owning
principal in the write predicate and distinguish a missing row from a stale or
invalid state without ever returning another principal's metadata.

## Sessions, isolation, and provider placement

One browser lease belongs to one run attempt and one profile. Concurrent use of
the same mutable profile is rejected unless the provider offers copy-on-write
isolation with a single serialized commit. The lease has a deadline and is
closed on terminal run, cancellation, policy invalidation, or worker loss. It
spans the run's parking on its own approval and its wait to resume; any other
parking, such as for the user's answer or a delegated child, closes it.

Two placements implement the same port:

- A device provider operates a dedicated profile on a connected user device
  through the reserved `device.*` routing seam. Device absence returns
  `tool.device_offline`.
- A hosted provider operates an isolated browser process with encrypted
  profile storage. It is preferred for reliable unattended schedules, but it
  requires the profile and login surfaces before rollout.

The ephemeral adapter launches a non-persistent headless Chromium child process
with a temporary home, scrubbed environment, downloads and service workers
disabled, popup closure, request interception, and the audited browser egress
proxy. Main-frame request interception enforces the exact navigation origins
before every document request and redirect. Resources and embedded frames load
automatically over public HTTPS. The dedicated browser proxy accepts only
CONNECT to valid public DNS hostnames on port 443, checks all resolved addresses,
and dials a checked address. It blocks plaintext HTTP, IP literals, loopback,
link-local, private, metadata, and single-label destinations. The sandbox and
ordinary worker proxy retain their exact allowlists. This adapter holds no
durable authentication state and is not the hosted-profile topology. A start that fails or is cancelled releases its proxy and browser.

The hosted-profile provider additionally runs in OS/container isolation with
resource limits, no host filesystem access, and encrypted profile storage.
That stronger boundary is required before persistent authentication or
unattended rollout. Playwright documents non-persistent contexts as isolated
incognito-like sessions and requires a separately installed browser binary;
see the [browser-context](https://playwright.dev/python/docs/api/class-browsercontext)
and [browser-installation](https://playwright.dev/python/docs/browsers)
documentation.

### Hosted profile control plane boundary

The hosted control plane is a separately deployed process, not a filesystem or
encryption helper imported by the API, worker, or model runtime. Its service
identity is the only Veetbot identity permitted to read the profile-encryption
key and profile-material volume. The orchestration processes receive neither.
The authenticated control channel accepts only provision, revoke, and delete;
it has no material-export, cookie-export, token-export, arbitrary-file, or
arbitrary-browser-command endpoint. Session material enters from outside only
through the device ceremony's single-use handoff on the direct surface channel,
which orchestration never carries.

Every request carries a trusted tenant, principal, profile identifier, exact
allowed-origin set, and an idempotency key. The service binds those values into
the encrypted record and rejects a replay whose scope differs. It returns only
an opaque provider reference and encryption-key version. Provider references
are random capabilities, are never filesystem paths, and are insufficient by
themselves: service authorization also verifies the caller identity and
tenant/principal binding. Revoke synchronously prevents new leases; delete is
idempotent and makes both active and future leases unusable before reporting
success.

Stored material uses authenticated encryption with a fresh nonce and binds the
profile identifier, tenant, principal, provider reference, allowed origins,
format version, and key version as authenticated metadata. Writes are atomic;
plaintext is never written to durable storage or logs. Startup fails closed
when the key source, storage permissions, or durable schema is invalid. Key
rotation is explicit and crash recoverable, retains the old key only while
records remain on that version, and never exposes either key to orchestration.

The initial store format is a versioned JSON envelope containing only the
authenticated metadata, a 96-bit random nonce, and ciphertext produced by
AES-256-GCM. The canonical JSON encoding of every metadata field is additional
authenticated data. Keys are exactly 256 bits and are resolved by an opaque
version through a service-local `ProfileKeyring`; no fallback or derived
default key exists. The implementation uses the maintained `cryptography`
package rather than implementing a primitive. Plaintext material is bounded to
64 MiB before encryption, the envelope is bounded before parsing, and malformed,
unknown-version, missing-key, duplicate-profile, or authentication-tag failures
fail closed.

`EncryptedProfileStore` is an internal service port, not an orchestration port.
It supports scoped create, metadata lookup by profile id or provider reference,
internal material load/update, revoke, delete, and one-record rotation. Create
is exclusive. Updates stage a same-directory file, flush and `fsync` it, replace
the destination atomically, and `fsync` the directory. Delete unlinks and
`fsync`s the directory. The filesystem adapter hashes opaque provider
references into filenames and never treats them as paths. On construction it
requires a private store directory, validates every existing envelope and its
authenticated tag, rejects duplicate profile ids, and therefore cannot start
partially over corrupt or inaccessible state.
The POSIX filesystem implementation serializes refresh-and-write operations
with a private store lock so two live service processes cannot assign different
provider references to the same profile or reuse one reference concurrently.

The lifecycle service uses the profile id as its durable idempotency identity.
A repeated provision with the exact tenant, principal, and origin scope returns
the original opaque reference after restart; a changed scope conflicts. Revoke
atomically records the revocation fence before returning, and internal material
loads then fail. Delete requires the exact profile/ref/scope tuple and is
idempotent only when nothing occupies either identity. Rotation decrypts with
the record's named old key and atomically rewrites under the current key. A
rotation sweep is restartable record by record: already-current records are
no-ops, and operators may remove an old key only after no envelope names it.

The session/data-plane port is distinct from the lifecycle control plane. It
opens a browser only for an authorized lease, applies the stored origin policy
server-side, and returns bounded observations rather than profile material.
Durable profile gate 8 therefore aggregates the isolated service,
encrypted-store tests, deployment isolation checks, hosted provider, and
session integration rather than treating the lifecycle client as sufficient.

### Lifecycle service HTTP and deployment contract

The lifecycle route family exposes exactly three authenticated mutations that
match the hosted client. The same isolated service also owns the separately
specified session and authentication route families plus unauthenticated
`/health/live` and `/health/ready` probes; it disables documentation and OpenAPI
routes. Every lifecycle mutation requires `application/json`, a Bearer service credential, and the
operation-specific `Idempotency-Key` value
`browser-profile:{profile_id}:{operation}`. Authentication runs before body
buffering. Bodies are capped at 64 KiB including chunked requests, request
models reject extra fields, route and body profile identifiers must match, and
all tenant, principal, reference, and origin bounds are validated before the
service core runs.

Provision returns only the provider name, opaque reference, and key version
with status 201. Revoke and delete return 204. Authentication failure is 401,
scope or replay conflict is 409, malformed input is 400, unsupported media is
415, an oversized body is 413, and an unexpected service failure is a generic
500. None of those responses or logs includes request bodies, authorization,
provider material, upstream diagnostics, filesystem paths, or exception text.
Liveness means only that the process can answer; readiness is true only after
configuration, keyring, and the complete encrypted store have validated.

The service reads its Bearer credential and session-capability secret from
private regular files and its keyring from a private directory containing a
`current` version file and base64-encoded `<version>.key` files. Paths must be
absolute, owned by the service uid, non-symlinks, and inaccessible to group or
other users. Unknown files, invalid version names, duplicate decoded keys,
missing current keys, and non-256-bit keys fail startup. Key and secret bytes
are never accepted through command-line arguments or ordinary environment
variables; environment values may name mount paths only.

The production container runs as a dedicated unprivileged uid with bounded
CPU, memory, process, and shared-memory resources; a read-only root filesystem;
all capabilities dropped; `no-new-privileges`; a temporary in-memory `/tmp`;
no Docker socket; no database credential or database network; an internal
control network; and a distinct outbound network used only through the audited
origin allowlist proxy. Its HTTP listener publishes only to host loopback for
an HTTPS reverse proxy. Only that container mounts the read-only service,
session, and key secrets and the writable named profile-material volume. The
API and worker receive the HTTPS endpoint and private-file client credential
needed to call it, but never mount the key directory or material volume. The
service image installs its pinned Chromium binary, has a dedicated entry point,
and does not start the public API, worker, or model runtime.

### Hosted session and lease contract

The hosted data plane is a second port and route family; it is not an expansion
of `BrowserProfileControlPlane`. Trusted composition supplies the profile id,
principal, provider reference, run id, attempt number, and deadline. None is a
model tool argument. Acquisition returns a random opaque lease reference to the
provider adapter, never to the model. The service permits at most one live
mutable lease for a profile, caps each requested deadline at fifteen minutes
and a lease's life at sixty, and treats a service restart as invalidating every
outstanding lease. The requested deadline is the run attempt's, never one tool
call's: the run deadline when the run has one, otherwise the cap. An acquire
that repeats a live lease's profile, principal, provider reference, run, and
attempt returns that lease and its action sequence, whatever deadline it asks
for, so a run resumed in another process continues its own page. A different
run cannot take a live lease whose run still needs it and is refused as
`tool.browser.profile_unavailable`. Later calls of the attempt, including one
resumed after its approval, reuse the lease while it outlives the call; the
provider drops a lease the service no longer honours or does not answer for,
and an expired lease is replaced. The acquisition is the attempt's as well
(ADR-0387): a call that ends while it is in flight, as its timeout ends it,
leaves the request running, and the attempt's next call waits for that request
instead of sending another. The provider ends it when the run ends, when
another attempt needs the profile, and sixty seconds after it started, which
fails as retryable `tool.browser.provider_unavailable`; a lease that arrives
unclaimed is released with the run by its acquisition's name, and one that
would expire within the call that claims it is replaced. A kept acquisition
that failed, or whose lease expired unclaimed, holds nothing. A session that
switches profiles keeps the provider it left reachable by upkeep, run release
and close until that provider has closed its lease and reported every save it
owes.

Every hosted browser is headed and shares one container, so the service
admits at most three at once (ADR-0145): each lease and each remote ceremony
counts one, and a device verification counts two from the moment its handoff
is accepted. A new lease or remote ceremony beyond that is refused before its
browser starts, as retryable `tool.browser.provider_unavailable`; re-attaching
to a live lease needs no room. A handoff that finds no room for its two
browsers still spends its capability and ends as a verification that could not
run.

A lease renews in steps of at most fifteen minutes, up to sixty minutes after
acquisition and never past the run's deadline, only while its run is running,
queued to resume, or parked on its own approval (ADR-0127). The run worker that
holds the lease runs this upkeep about once a minute. It renews a lease within
five minutes of expiry and closes one whose run has ended, including a run
cancelled while parked. Renewing an expired or revoked lease fails. The
service rechecks expiry under the same lock that extends the deadline.
When renewal extends a live lease after a successful operation, the service
can save the idle browser's current session under its lease lock (ADR-0393).
A sign-in interruption leaves the page ineligible. A capture that meets
expiry or closure is discarded. A started write finishes before the close
starts its page and capture timeout. The caller's answer deadline still
applies, and a retry joins the same close. A checkpoint never confirms a close.

Every navigate, observe, and act request authenticates the service caller and
revalidates the complete lease tuple, expiry, revocation fence, allowed origins,
and operation sequence before browser dispatch. Action also revalidates the
page revision. Closing a healthy lease seals the browser runtime's storage state
back into the encrypted profile before releasing exclusivity: until that write
completes, a new lease or sign-in ceremony for the profile is refused as for a
pending lease, so none can be overwritten by it. The close runs as the
service's own task, so a cancelled request leaves it running and a retried
close waits for it. Reading the storage state is bounded to thirty seconds; a
close that cannot read it in time closes the lease unsealed. The write and the
browser's shutdown are never cut short, and the runtime finishes a release its caller was cancelled out of: each that outlasts thirty seconds is
logged as stalled, and the profile stays reserved, its browser counted against
capacity, until the browser has stopped (ADR-0387). A close, release or
revocation still waiting after twenty-five seconds is answered `503
tool.browser.provider_unavailable` while its close runs on, and a retry waits
for the same close; waiting for the service lock counts against that bound. A
sign-in's browser stops as the service's own task, outside the lock, with its
profile reserved until it has stopped. Every teardown, expiry included, lets an
operation already admitted on the lease finish first. Revocation ends a
browser start at once. A seal that fails, as when
the store refuses the write of a profile revoked meanwhile, still stops the
browser. A failed or
expired lease is closed without sealing its state or accepting client-supplied
profile bytes, however late the close arrives.

Each lease has its own reference, derived from a random value and the lease's
scope, so a close retried after its acknowledgement was lost never closes a
later lease of the same run attempt. Each acquisition carries a name, a random
`acquisition_id` that only its caller holds, which the service records on the
lease it answers with. A caller whose acquisition answer never arrived holds no
reference; once that attempt's run has ended or given the provider up, it
releases the acquisition by its name. The service closes only the lease that
name holds (an acquisition that joins a live lease is one more name holding it,
the lease closing once the last is released) and answers once that close has
finished. A close saves the profile only if some operation used the lease, and
answers `409 tool.browser.profile_not_saved`, as does a retry of it for two
hours from the stop, however many other saves fail meanwhile, when that save
failed or missed its deadline. Only a close on record as kept confirms a save,
never a used browser expiry or revocation stopped unsaved, and a release of a
name the instance has not seen is answered as not saved unless its
`issued_under` is the token that instance sends in
`X-Veetbot-Browser-Instance`, which changes when it forgets, once its two hours
are over, one of its at most 4,096 owned, admitted names (a new name past that
bound is refused, retryably); a close with no record, as after a restart, is
answered as not saved. A repeat of a named acquisition may carry, as
`issued_under`, the token last heard before the name was first sent, and an
instance that never saw the name refuses it unless the token is its own, while
the worker keeps that name owed, since the lost first answer may have published
a lease elsewhere. A repeated release keeps the name no longer than two hours
from its first release. If a failed save's close record expires first, the
released name retains that failure until its own expiry. Retrying cannot turn
the failure into success or extend either deadline.
A repeat of an acquisition name still in flight is
answered `503`. A refusal worth retrying, such as a browser that never started,
is answered `503`. Expiry and revocation stop a browser, unsaved, through the
same tracked close; an acquisition of that name still in flight publishes none,
and an unknown name sent under the answering instance is answered as released.
At most 256 releases are remembered, each for its hour and never displaced:
past that, a release of a name the service never admitted is answered `503` and
stays owed, while an admitted name is closed, fenced and told its outcome. A
lease answers to at most 32 names, all kept for reporting a failed save, and a
worker reports a release it gives up on after two hours unanswered as not
saved. A browser that has not started in sixty seconds is stopped and its
acquisition fails as retryable (ADR-0387). The service owns the shutdown of a
browser that published no lease or sign-in, so a cancelled acquisition or sign-in start never cuts it
short, and revocation waits for it. The orchestration caller can never upload,
download, or name a filesystem path for profile material.

Revocation first persists the encrypted revocation fence and then synchronously
closes every live runtime for that profile. New operations fail from the fence
even if a stale process retains a lease reference. Deletion requires that fence,
persisting it first when the profile was not yet revoked so that no browser or
sign-in starts while deletion waits, closes any residual runtime, deletes encrypted material, and invalidates any
authentication ceremony. Lease references are stored only as keyed hashes in
service memory, compared in constant time, bounded to 128 characters, and never
logged.

The data-plane HTTP surface consists only of acquire, renew, navigate,
observe, act, upload, close, and release-acquisition. It uses the same authenticate-before-buffering
boundary, 64-KiB JSON ceiling (7 MiB only for image upload), generic error
responses, and exact idempotency
rules as lifecycle. Acquire, renew, and close are idempotent for the same
complete request. Navigate and observe are read-only. Act is sequence-bound and
never retried after dispatch; an ambiguous response is
`tool.browser.outcome_unknown`, and the provider then retires the lease.

Navigate, observe, and act responses may also carry secret-free element facts
as an optional sibling of the observation, which a caller that does not know
them ignores: a closed field kind, which follows what the runtime acts on, so
a text area, a region the page made editable, a select, a native check box or
radio, and a choice control the page built from another element are each a
kind of their own; the element's label sources (accessible-name
attributes, associated labels, alternative text, button values, and visible
text, each capped at 256 characters), leaving out only a source the classifier
reads exactly as the element's name, so one that merely normalizes to it, such
as "Continue $" beside "Continue", is carried, where the associated labels include
those of any check box or radio a click on it would change, through a label
or inside it; whether any label source was cut, or was longer than the 1,024
characters the runtime reads; whether a link or form target is
same-origin, its first path segment, and whether any of its path segments is
sensitive; a download flag; and the enclosing dialog's accessible name, capped
at 128 characters. A form target is where the browser would submit: the
formaction of the submit control a click activates or, for Enter in a field,
of the form's default button, else the form's action. An element's form is its
form owner, including the one a form-associated custom element names with its
`form` attribute. A fragment or empty link
has no target only when it stays on the page, since a `<base>` element can
send it elsewhere; a `javascript:` link, and any target that is not HTTPS, is
outside every origin. An SVG link's targets are both its written and its
animated value. Facts follow the flat tree the browser renders, through
open shadow roots and slots: visible text includes what a shadow root renders,
an `aria-labelledby` reference resolves in the element's own tree, and a form's
default button is found in the form's own tree. A click lands on whatever lies
at the element's centre, so the targets are those of the link or submit control
around the element, its label's control, and every link and submit control
inside it; the facts carry one target that is inside a prefix only when every
one of them is. An element with an embedded document or an image map inside
it, or an SVG `<use>` whose copy could hold a link or embedded content or
comes from another document, or one too large to walk, has a target outside
every origin. Raw target URLs never leave the
runtime. Facts feed the
action classifier and the approval view and never enter a model-visible
result. An act request may carry a dispatch constraint naming the grant kind,
origins, an optional path prefix, an expiry, a consequence ceiling, and a text
cap. The runtime uses it only to refuse: before dispatch it checks the expiry,
the live page URL, and the live element's labels, consequence, and facts, and
it refuses an element with a label source longer than the 1,024 characters it
reads. For a selection it reads every option the selection could choose, by
value or by label with white space collapsed and wherever it lies in the list,
with that option's label, value, text, accessible name, title, and group
label, and it refuses a select with more than 4,096 options or more than 64
that match.
The same read arms a click guard: until the action is sent, it stops, with its
default action, any trusted click aimed at an element the read did not cover,
which are the element, its ancestors and descendants, the controls of labels
among them, and its form's default button; if it had to, the act's outcome is
`tool.browser.outcome_unknown`. Only the act's own input makes trusted clicks,
so a control that lies over the click point inside the button or link around
the element, where the click is aimed, or a label whose control the page swaps
after the read, never takes the click.
A key press or typed text goes to whatever holds focus, so under a constraint
the runtime focuses the element and refuses unless the element itself then
holds focus, through open shadow roots, and never an embedded document. Until
the key or text is sent, it stops, with its default action, any key or text
event aimed at another element; if it had to, the act's outcome is
`tool.browser.outcome_unknown`. While a task-grant act runs and settles, the
runtime also refuses every document request, in any frame, and every
hyperlink-auditing ping whose URL is not on the grant's origin inside its
prefix with no sensitive segment, whatever the page hid from the facts, such
as a closed shadow root. When it refuses the page's own document, the page is
left on the browser's error page and the act's outcome is
`tool.browser.outcome_unknown`. A new window never loads, including its first
navigation, which it issues before its frame exists. The ephemeral adapter's
headless browser denies web-created windows inside Chromium before creation,
so a popup cannot submit while an asynchronous close is pending.

Full headed Chromium has no such switch. Both modes use native Chromium
request interception so destinations decide CORS preflights.

In every hosted browser (ADR-0145), documents keep the site's CSP and gain a
sandbox policy that permits scripts, forms, same-origin access and navigation,
but denies popups. HTTPX streams each document through the same audited proxy
with Chromium's headers and cookies. The runtime allows one document exchange
at a time and refuses wire or decoded bodies over 8 MiB and unsupported content
encodings. It fulfills the response with the decoded bytes. Chromium checks
each redirect through the origin guard. The stream does not follow redirects,
retry failed forms, or use the browser's TLS fingerprint. The owner's device
web view is unaffected. The policy still prevents `document.domain` relaxation.

Unexpected pages retain a closure guard. Popup closure uses the
Chromium target protocol so context interception remains active until the
target is destroyed; marking a Playwright page as closing first can bypass
interception of a form submitted from its initial blank document. The guard
waits for the close event before detaching its protocol session. If closure
fails or is cancelled while the popup is still open, the runtime ends the
whole browser session. Page script is outside
these checks, an accepted limit of ADR-0129: it can change the page's own
controls, as `element.click()` from the element's own handler does on a
check box, and send its own requests on the allowed origins, and a document it
requests after the act settles, such as a refresh or timer the act scheduled
for later, is not fenced.
`tool.browser.grant_not_applicable` is a refusal given before dispatch; the
lease and its action sequence are unchanged, and the runtime forgets the
observation's element handles, so the next action needs a new observation
(ADR-0129).

### User-controlled authentication ceremony

Authentication has a public orchestration record and a direct isolated-service
channel. `POST /v1/browser-profiles/{profile_id}/authentication-ceremonies`
requires `browser.profile.write`, reads the profile through tenant/principal
scope, and asks the isolated service to begin a five-minute, single-use
ceremony in `remote` mode, the default, or `device` mode (see the device
sign-in ceremony below). The response contains a public ceremony id, expiry,
status, and a direct launch URL. The URL's fragment capability is 256 random
bits in either mode, is returned once, and is never persisted, logged, included
in events, or accepted from a model tool. List, status, cancellation, and
profile views never return it.

Admission permits at most one unexpired non-terminal ceremony per owned
profile. The application acquires a profile-scoped repository lock before the
active-record check and holds it through isolated-service launch and durable
record creation. PostgreSQL implements that lock with `SELECT ... FOR UPDATE`
inside the same unit of work; a concurrent begin waits, observes the winner's
record, and returns `409 conflict` without launching another ceremony. The lock
wait is capped at five seconds, while the isolated-service launch has a separate
thirty-second total application deadline; neither can hold the transaction
indefinitely.

The launch channel terminates at the isolated browser service, not the public
API or worker. A same-site, no-store browser surface binds its unguessable
capability to the profile, principal, expiry, and one browser runtime. Password,
passkey, MFA, CAPTCHA, and consent interaction occurs inside that browser
surface. The orchestration API sees neither keystrokes nor browser protocol
frames and has no generic proxy endpoint.

The remote ceremony's browser is headed (ADR-0106). Websites attach an
abuse-classification signal to the login request and refuse a browser that
reports itself headless, answering even correct credentials with a generic
credential error. The isolated runtime therefore launches full Chromium for an
interactive ceremony. On Linux it first starts a private virtual display for
that one ceremony, passes only that display to the browser's scrubbed
environment, and destroys it when the runtime closes; elsewhere it uses the
native display. A display that cannot start fails the launch as
`tool.browser.provider_unavailable`; the runtime never falls back to headless.
The browser reports its real user agent and automation state: the runtime
overrides no user agent and masks no automation indicator, so a website that
still refuses the browser is never evaded. A website can refuse a headless
browser on any page, so run-attempt leases and a device sign-in's two
verification browsers are headed in the same way, each on a private display
of its own (ADR-0145). The direct surface relays each key as the user presses
it,
and the runtime delivers text as one key press per character with no added
timing; a field that fills with no keyboard events is scored as automated and
refused.

Full Chromium asks its vendor's services for things no page requested, which
the headless shell does not. A hosted browser's launch turns off each such
request that has a switch (ADR-0146): the query to the autofill service that
describes the forms on a page, the network-time query, the search engine's
AI Mode eligibility request and idle connection, and the push-messaging
check-in with the registrations and long-lived connection that follow it.
Chromium honours only its last feature-disabling switch and Playwright passes
one of its own, so the runtime's switch repeats Playwright's list, and a test
compares the two. The service image carries a managed policy, in the
directory each Chromium flavour reads, that stops the spelling-dictionary
download, which has no switch. One request remains: the browser lists Google
accounts at `accounts.google.com` once as it starts, from its own empty
profile, with no cookie. It has no switch, and the proxy does not refuse a
host that websites load for sign-in. None of these settings changes what a
website can observe of the browser. Each depends on the Chromium build that a
Playwright version installs, so hosted CI measures the built image's own
requests on both architectures whenever the image, its limits, the Playwright
version or the switches change (ADR-0152).

For a remote ceremony the trusted client presents the returned launch URL behind
a user-initiated continue action and treats a rejected platform handoff as a
failed setup. It cancels the ceremony and revokes and deletes the unused profile
so retry does not collide with abandoned state. It also surrenders a live
ceremony when the connection that began it changes: before it replaces or
deletes that bearer credential it cancels the ceremony through the transport and
credential that began it and drops the retained launch URL, so a capability
bound to the former principal cannot outlive it in a client the user has
repointed. That cancellation is best effort, since the former credential may
already be rejected, and it never blocks the connection change; the client
forgets the ceremony either way. The direct surface explains the screenshot and
focused-field interaction, disables its credential controls until the runtime
connects, and tells the user to return to the client and start over when the
non-persisted fragment capability is missing or expired. After the user clicks
a website field in the screenshot, a capture field on the surface takes focus:
each character, paste, or completed composition is relayed as a text event and
each navigation key as a key event, in order, as it happens, with no separate
send step. The capture field is cleared as each event is taken, and typed text
is never placed in diagnostics or durable client state. When an event fails,
the surface drops the rest of the queue and tells the user to clear the field
and type again, so a password is never submitted with a character missing.
The screenshot is a compressed picture of the page at the page's own size: a
window wide enough shows it unscaled, and a narrower one scrolls it rather than
shrinking it. The surface has at most one screenshot request in flight, and asks
every quarter second for ten seconds after the user's last interaction and every
second otherwise or while the tab is hidden.

Only the isolated service determines completion. It may report `ready`,
`needs_user`, `authentication_required`, `expired`, or `cancelled`; no caller
can assert success. In the remote ceremony a caller cannot submit a
credential. In the device ceremony the user's client submits the site session
once, and the service's own verification decides the outcome. CAPTCHA, MFA,
reauthentication, consent, password fields, and one-time-code fields keep a
remote ceremony in `needs_user` until the user completes them directly. A
password or one-time-code field counts in a visible frame of the page as well as
in the page itself, because some websites keep their sign-in form in a frame
(ADR-0288).

A visible security-verification heading or a remembered-account **Sign in as**
link/button also counts as an unresolved sign-in (ADR-0316), in both ceremony
verification and ordinary browser readiness. Remembering an account is not
evidence of an authenticated session. Hidden controls and incidental article
text do not trigger these checks; the checks never interact with the challenge.
A visible heading that reads **Sign in or create account** or **Sign in or
create an account** also interrupts automation and counts as a sign-in prompt
during verification, even before the site asks for a password. A link or a
paragraph with the same words does not count. An invitation alone on the
confirmed page can also appear beside public content. If that is the only
prompt in the empty-session browser and it stays at or below the confirmed
path, both device and remote verification return an unconfirmed result and
preserve the saved profile. An invitation alone does not end the empty
browser's wait for application requests. Both checks inspect the page
again when those requests settle. A generic check can then keep watching
for a form within its existing deadline. A configured site proceeds to its
account check without extra polling and still compares the empty browser's
account and readiness markers after an allowed redirect that showed only
an invitation.
A security interstitial in either verification browser makes the comparison
unconfirmed, including configured-site checks. Passing a bot check alone is
not proof of authentication; a blocked empty-session control supplies no such
proof. Internal page evidence distinguishes this from a sign-in prompt using
only a boolean, with no additional page data in logs or public responses.

In the remote ceremony the runtime reports `ready` only on evidence of a sign-in
it mediated itself: during this ceremony the user sent text while one of those
challenges was visible, no challenge is visible now, the page is on an allowed
origin, and the context holds storage state. Storage state is not that evidence.
A signed-out page sets analytics and consent cookies with no user action, and
they keep arriving after the launch navigation, so neither their presence nor a
change since launch distinguishes a sign-in; clicks alone, such as dismissing a
consent banner, do not either. Until the evidence exists a page that shows no
challenge stays `authentication_required`, including a page that saved state
already signs in, where the user signs in again or cancels. The runtime keeps
one boolean for this rule and never inspects, compares, or records the text the
user sent or any cookie value. Once set, the boolean holds until the runtime
closes, so a later text event types without repeating the scan.

That evidence is necessary, not sufficient. The runtime is site-independent: a
profile names allowed origins and nothing about a site's pages, so no marker
tells it that a page is signed in. A sign-in the site rejects normally shows its
form again and stays `needs_user`. One that replaces the form with a page
showing no challenge, or a status check made between submission and the site's
answer, can still seal a profile that holds no session. Such a profile grants
nothing: the model cannot type into a password or one-time-code field, so a run
meets the signed-out page and the user repeats the ceremony. A signed-in marker
declared per site would close the gap; the profile contract carries none, and
cookie names or flags are not a substitute, since sites keep sessions in
script-readable cookies and in origin storage as well.

A ready result atomically seals storage state, releases the authentication
lease, and advances metadata from `AUTHENTICATION_REQUIRED` or `NEEDS_USER` to
`READY`. Failure and expiry discard the runtime state and never overwrite the
last sealed profile.

A sign-in the user finishes without returning to the client is not lost. While
a remote ceremony is open, the client refreshes its status whenever the app
becomes active and whenever Website Access appears. On opening Website Access
it also refreshes the newest open ceremony of each profile that is not ready.
The service sweeps every fifteen seconds and closes expired runtimes without
waiting for a request. It checks each open remote ceremony once in its last
twenty seconds and seals it only when two checks 2.5 seconds apart both find
the evidence above, so a check made while a submission is in flight does not
seal. A status check or sweep already deciding a ceremony when its five minutes
end runs to its own thirty-second budget, which for a sweep starts at its first
check, so a sign-in finished in the last seconds is still saved; the browser
surface closes at the limit either way, and neither starts deciding after it.
The service keeps each terminal outcome for twenty-four hours, in memory,
so the public record can still learn it.

### Device sign-in ceremony

The device ceremony (ADR-0128) serves websites that refuse an
automation-flagged sign-in from the service's datacenter address but accept a
session created elsewhere. The user signs in on their own device, and the
isolated service receives only that site's session, verifies it from its own
address, and seals it.

Begin takes `mode: "device"` on the same route, with the same scope, admission
lock, one-open-ceremony rule, five-minute expiry, and login-URL validation as
the remote ceremony. The isolated service starts no browser. Its launch URL is
`/authentication/{ceremony_id}/handoff` on the ceremony origin, with the
capability in the fragment. That capability authorizes only the handoff: it
opens no frame and sends no event, and a remote capability cannot hand off.
The trusted client begins a device ceremony only when the user confirms they
are signed in, so the capability lives for seconds, and sends the root of the
confirmed page's origin as the login URL. Beginning either kind of ceremony
advances the profile generation (see the profile control-plane contract). The
begin response is `Cache-Control: private, no-store`. The isolated service can
refuse device begins by configuration, with
`tool.browser.provider_unavailable`, without affecting remote ones.

The client signs the user in inside its own app. By default it uses a private,
non-persistent store. An existing Kindle login can opt into a separate WebKit
store on this device (ADR-0393). An open window loses the option to remember
a login on revocation or when the latest profile list omits the login or
changes its origins. Only the latest profile refresh on the current
connection may reconcile bindings and publish the list. Sign-in checks
wait for that refresh before selecting a login. Saving or forgetting a connection
waits for registered removals before retiring the original transport,
including when the address and credential stay the same. Forget closes chat
and detaches the API client and remembered stores immediately. It attempts
notification device revocation and cancellation of a known open hosted
sign-in before deleting the saved token. Only after local deletion does
Forget wait for outstanding remote sign-in starts and their cleanup on
the original connection. A late profile cannot start a ceremony. A late ceremony is
cancelled without publishing its link, and only a newly created, unused
profile is removed. A subsequent list refresh is outside this wait.
When a confirmed removal has
already sent that cancellation, the original transport finishes the request
and removal with its in-memory credential. Confirmed deletion
removes the row immediately. The subsequent profile refresh runs separately
so a slow list response cannot delay local credential deletion. During the change
Remove is disabled. Confirmation registers removal immediately for the
connection shown. A refused or unconfirmed removal keeps its retry notice
in Settings until the owner dismisses it, even after the connection changes. Local Forget
alone still allows a fresh opt-in.
When removing a login, the client replaces
the binding with a pending store identifier in the same preferences write.
It retries interrupted erasure on launch. Only successful removal of the
store retires its identifier because a closing window can still write data.
Website access shows pending erasure independently of the hosted login list.
It reports completion only after all bindings and pending stores are gone.
Both modes use the platform's default user agent, with no user
script, script message handler, or automation setting, so it reads nothing the
user types. Top-level navigation stays on the profile's allowed origins. New
windows, downloads, and other schemes are refused; subframes load as the site's
resources do. Before a new profile exists, the first load may adopt a redirect
between a bare hostname and its `www` subdomain as the profile's origin. Also
before a new profile exists, a top-level move to another host of the same
registrable domain, approximated as for website offers and on the default HTTPS
port, is held back and named to the user, who may allow that exact origin. The window then
loads the page, and the profile is created with every allowed origin, up to the
64-origin limit (ADR-0287). A page cannot add an origin by itself, any other host
stays refused, and an existing profile's origins never change. When
the user confirms, the client reads the store's cookies and keeps those whose
domain is an allowed host or a parent of one. It reads `localStorage` of the
allowed origins it visited in an isolated script world, and sends them once per ceremony with
the confirmed page's URL. It then clears a private store. Only the opted-in
Kindle store keeps website data, until forgotten or disconnected. The app never logs
a cookie, storage value or capability, never copies one into preferences or
published state, and never sends the handoff with its Veetbot API credential or to
any address but the launch URL. A begin whose answer is lost, or that meets an
open ceremony, is recovered once by cancelling the newest open ceremony and
beginning again.

After an explicit `409 tool.browser.provider_unavailable` handoff response,
the native client closes the failed ceremony and requires its authoritative
`cancelled` outcome before starting another (ADR-0316). One press permits at
most three sequential handoffs, each in a fresh ceremony with a new single-use
capability and the same locally scoped session. The retry delays are 0.5 and
1 second; the window shows the attempt number. A retry begin does not recover
an open-ceremony conflict by cancelling another ceremony. Unknown outcomes,
other refusals, unsuccessful closure, cancellation, a closed window or a
changed connection stop retries. Session material stays only in the completion
call's local variables. Every attempt runs the full unchanged thirty-second
server verification; the user operation may take roughly ninety seconds plus
orchestration and cleanup. A transport failure still uses status reconciliation
and never replays a handoff.

`POST /authentication/{ceremony_id}/handoff` is a direct surface route. The
boundary authenticates `X-Browser-Ceremony-Capability` before buffering, then
requires `application/json` and at most 1 MiB. The reverse proxy allows that
size on this path only and streams the body to the service unbuffered, so it is
never written to the proxy's disk. Every surface path carries the ceremony id
in the lowercase hyphenated form the service issues, and nothing follows the
operation. The proxy's handoff location is anchored at the absolute end of the
path, and the boundary answers any other path under `/authentication/`,
including one with a decoded trailing newline, with `404` before reading its
body. The body has exactly `confirmed_url`,
`cookies`, and `origins`, in Playwright's storage-state field names.
`confirmed_url` is a public HTTPS URL on an allowed origin. Each of at most 300
cookies has exactly `name`, `value`, `domain`, `path`, `expires`, `httpOnly`,
`secure`, and `sameSite`, with these constraints:

- a name of 1 to 256 printable characters other than separators;
- a value without control characters or `;`, with name and value together at
  most 4096 bytes;
- a lowercase ASCII domain with at most one leading dot;
- a path starting with `/`;
- a numeric `expires` of `-1` or Unix seconds, fractions allowed;
- `sameSite` of `Strict`, `Lax`, or `None`, with `None` only when secure;
- `__Host-` and `__Secure-` prefixes carrying their attributes.

Each of at most 64 origins has a normalized `origin` and at most 2000
`localStorage` items whose names are at most 1024 characters. Duplicate cookie
`(name, domain, path)` triples, origins, or item names are invalid. A malformed
body is `400 invalid_request` and leaves the capability usable.

The service filters without trusting the client's filter:

- It keeps a host-only cookie only when its domain equals an allowed origin's
  host.
- It keeps a domain cookie only when its domain, without the dot, equals an
  allowed host or is a parent of one, and is not a public suffix under the
  Public Suffix List, private entries included.
- It drops a cookie whose domain is an IP address or ends in an all-digit
  label.
- It drops expired cookies and cuts expiries beyond 400 days.
- It keeps storage only for an exactly allowed origin.

The first well-formed handoff consumes the capability, whatever follows; a
repeated or concurrent handoff is `401`. The service verifies without holding
its service-wide lock. It starts two headed run-attempt runtimes (ADR-0145)
through the audited egress proxy, one from the filtered state and one from
none, and loads
the confirmed page in both until `DOMContentLoaded`, including deferred
scripts, then waits up to five seconds for the network to be briefly idle,
within thirty seconds in total. A pending image, including one inside an
embedded page, does not hold verification until the full-page `load` event.
The five-second network wait expiring does not make a pending authentication
request safe to ignore: documents, scripts, stylesheets, XHR and fetch requests
must finish and remain idle for 500 ms before the path and challenge evidence
below can be positive. A signed-out control whose page still reads as signed in
then keeps looking for a sign-in field until five seconds before that limit, or
until it leaves the confirmed path, because a site such as Chase draws its framed
form after its requests go quiet. A pair then passes only if the signed-in page has been
watched for at least three seconds longer than the control's page, each from its own load:
it keeps looking until then, a form or a move away there ends `session_signed_out`, and too
little time left ends `session_unconfirmed`. A new document on the signed-in copy restarts
its age. A configured site definition neither waits
nor looks again (ADR-0297). Its signed-in copy waits at most three seconds for
its requests, then is read until the configured account shows; its control keeps
the full wait (ADR-0388). A fetch or XHR event stream with HTTP 200 and media
type `text/event-stream` instead counts as established when its response
headers arrive (ADR-0147); its continuing body does not hold the wait open.
The media type is case-insensitive and may have parameters. An unanswered
stream, another status or media type, and every ordinary application request
still wait for completion. A visible sign-in challenge, disallowed origin, or path
outside the confirmed page is already negative evidence; background work on
that signed-out page does not hold verification open. Without a site definition, a possible signed-in
page whose application requests never settle fails verification at the
overall deadline. Request listeners are removed on every
exit, including cancellation; no request URL or content becomes a diagnostic.

The result is `ready` only when the site itself tells the two apart. With the
session, the page stays on an allowed origin at the confirmed path or below it
and shows no sign-in challenge. Without it, the page shows a challenge, moves
to another path, or leaves the allowed origins. That also shows the site
accepts the session from the service's address. On `ready`, and only while the
ceremony is live and the profile unrevoked, the service seals the verifying
runtime's own storage state as a healthy lease close would, replacing the
previous material.

Every other outcome writes nothing, keeps the last sealed profile, ends the
ceremony `cancelled`, and returns a fixed code:

| Status | Code | Meaning |
| --- | --- | --- |
| `422` | `session_empty` | nothing in scope remained |
| `422` | `session_signed_out` | with the session the page showed a challenge, moved, or left the allowed origins |
| `422` | `session_unconfirmed` | the page behaves the same without the session |
| `409` | `tool.browser.provider_unavailable` | verification could not run or exceeded its time |
| `409` | `tool.browser.profile_unavailable` | the profile was revoked or deleted meanwhile |

Both runtimes close in every case. A ready handoff returns `200` with
`{"status": "ready"}`, and the client then reads the ceremony status through
the public API, which moves the profile to `READY`. Nothing from the body, and
not the capability, is logged, placed in an error, event, metric, or
diagnostic, or kept after the handoff returns. The route and its boundary answer
every failure with a fixed response, and the service's log configuration
replaces the text, traceback, and causes of any logged exception, including
the web server's own records, with a fixed message and the exception's class.

The handoff path writes one diagnostic of its own (ADR-0128, amendment of
2026-10-06). A verification that started its two loads and ends
`409 tool.browser.provider_unavailable` writes a single warning record to the
service log, so an operator can tell where it stopped. The message is always
`device verification did not finish`, followed by only these values:

- The load that stopped it, `with_session` or `without_session`, with the
  stage that load was in. A load that failed is named alone. Otherwise every
  load the deadline interrupted is named. When both pages had loaded,
  `with_session` is named at `capture`.
- The seconds since the loads were started, to one decimal place.

The stages are, in order:

| Stage | What the load is doing |
| --- | --- |
| `start` | starting the egress proxy and the browser |
| `navigate` | loading the confirmed page until `DOMContentLoaded` |
| `idle` | waiting up to five seconds for the network to be briefly idle |
| `inspect` | reading where the page landed and whether it shows a sign-in challenge |
| `settle` | waiting for the application's requests to finish and stay idle |
| `reinspect` | looking for a sign-in challenge again after that wait |
| `capture` | reading the verifying browser's storage state |

The record holds nothing else: no ceremony, profile, tenant, or principal
identifier; no URL, origin, path, or page content; no cookie, storage value, or
capability; and no exception class or text. The runtime reports each stage as
it begins, because the deadline reaches a load as a cancellation, which cannot
say where it landed. The service keeps only a value from the table; any other
value fails that load and is not recorded. A verification that ends `ready` or
with a `422` code writes no record, and neither does a handoff refused before
its loads start. The response is the same fixed body in every case.

The handoff crosses TLS 1.2 or later to the ceremony host and then host
loopback, the path the remote ceremony's keystrokes already take, and adds no
application-layer encryption (ADR-0128). The device ceremony cannot sign in to a
site that keeps its session in IndexedDB, `sessionStorage`, or a device-bound
credential, or that needs a passkey or an identity provider on another origin.
The remote ceremony stays available for those.

### Profile API contract

The public API adds profile create/list/get/revoke/delete and authentication
ceremony begin/status/cancel routes. They use only `BrowserProfileView` and
`BrowserAuthenticationView`; neither includes provider references, lease
references, launch capabilities after creation, key versions, storage state, or
provider diagnostics. Cross-principal access is 404. Creation validates one to
64 unique public-HTTPS origins. Revoke is generation guarded and takes effect
before returning. Delete is allowed only after revoke. Every mutation is
idempotent under the ordinary HTTP idempotency contract. Ceremony begin takes
an optional `mode` of `remote`, the default, or `device`; any other value is
`400 malformed_request`. The begin response, the only one that carries a
launch capability, is `Cache-Control: private, no-store`.

Before launching authentication, the application validates the login URL against
the owned profile's exact public-HTTPS origins, including the distinction
between a bare hostname and its `www` subdomain. Invalid or mismatched URLs
return `400 malformed_request` with a fixed, actionable message and no submitted
URL or provider diagnostics. Scope and profile ownership are checked first;
rejection starts no provider operation and leaves the profile available for a
corrected retry.

In a remote ceremony a site can still redirect the launch navigation to an
origin the profile does not list, most often from a bare hostname to its `www`
subdomain. Chromium does not consult Playwright's route handler for each
redirect, so the runtime uses Chromium request-stage document interception to
refuse each disallowed hop before dispatch, even when that host previously
served a page resource. The isolated runtime records the disallowed navigation
request, reports the launch as `tool.browser.url_disallowed`, and discards the
browser; any other launch navigation failure is
`tool.browser.provider_unavailable`. Neither carries raw browser text. The launch
only opens the page: it does not read it for an agent, so a page that keeps
moving as it loads still reaches the owner. Finishing the sign-in likewise reads
only the page's address before verifying the session. Each verification browser
checks the currently matching challenge headings and account controls in its
document, including when the page continuously changes its URL fragment. A
status read interrupted by a document replacement leaves the ceremony pending
until its next poll.
The application turns the disallowed
redirect into the same `400 malformed_request`
with a fixed message that names the bare-versus-`www` case and asks for the
website's final address, creates no ceremony record, and leaves the profile
available for a corrected retry.

The native Website Access surface requires one Website URL: a home page or a
login page. An omitted scheme defaults to HTTPS. The client derives the primary
allowed origin from that URL and opens the full URL, preserving its path, query,
and fragment. It signs in on the device by default and offers the remote
browser as the alternative, and any profile that is not revoked can be signed
in again on the device or, from that window, through the remote browser, where
backing out keeps the profile (ADR-0288). A profile remembers how its latest
sign-in began (`last_sign_in_mode`), and Sign in again, the chat's sign-in card
and the website offer reopen that way; a profile last signed in through the
remote browser keeps **Use this device** on its row (ADR-0297). Website scripts, stylesheets, images, fonts,
cross-origin APIs, and embedded verification frames load automatically without
CDN configuration. This resource permission also applies when an existing
profile is reused. A resource origin cannot authorize top-level navigation or an
agent action; every document redirect is checked before dispatch. Ordinary
browser cookie and CORS rules, private-network denial, and user-only
authentication remain in force.

`POST /v1/sessions` also accepts an optional `browser_profile_id` from a trusted
authenticated client surface. Supplying it requires `browser.profile.read`; the
service re-reads the profile under the request principal and accepts only
`READY`. It persists only the opaque UUID as reserved session metadata. The
field never appears in a model tool schema or prompt, and a model-authored
message or metadata object cannot select a profile. Hosted composition without
a deployment-wide `BROWSER_PROFILE_ID` resolves this binding before checking
the selected profile's exact origin policy and acquiring its run-attempt lease.

## Policy, approvals, and standing grants

Navigation and observation satisfy `NETWORK_READ` only when their target is a
trusted `browser_provider`, their exact tool classification matches this
document, and the provider binding enforces the origin policy. Otherwise they
are denied.

`browser.act` retains its external-write classification. In addition to the
ADR-0209 ordinary-interaction permission below, ADR-0168 permits scrolling: the default policy permits a validated scroll of
1–2,000 pixels in either direction through the isolated browser provider.
Only revision, reference, integer delta and an optional validated observation
postcondition are admitted. Other action kinds, unknown fields and classification
mismatches cannot use this permission. It works for both interactive and
scheduled tasks. The pipeline supplies the newest user message's trust separately
from page-result taint: reading a feed does not remove an owner's permission,
while a turn opened by untrusted content still requires approval. Hardline rules,
profile and origin checks, revision checks, serial dispatch, effect recording,
non-idempotent recovery and run budgets remain in force. A scroll may invoke
site JavaScript; this is explicit authority for the gesture, not proof of no
website side effects. A custom policy may keep requiring approval or deny it.

ADR-0209 adds `BROWSER_RESEARCH_ENABLED` (default `1`) as an application
authorization for ordinary interactions; set it to `0` to retain approvals.
Scrolls retain the permission above. Other ordinary actions use an application
check of the persisted owner or scheduler seed, owner-selected READY profile,
current policy and fresh observation. The isolated browser repeats the existing
task-grant label, field, text, same-origin and consequence checks on the live
page, without the single-path restriction. It also confines document requests to
that origin and nonsensitive paths. Unknown ordinary controls are permitted;
named consequences still need approval. Each action records `browser_research`
authority and a profile/generation/source reference, with a deadline-bound
`research` dispatch constraint. No grant is created. Child runs and untrusted
inputs cannot use this permission. ADR-0129 G5 restricts turns that called
a non-browser tool since the owner's message, subject to the exceptions
below. Profile, revision, effect and budget checks remain. Composition
requires the default bounded-scroll rule with approval otherwise. Custom
unconditional approval or deny rules retain their behavior.
ADR-0263 narrows G5's non-browser tools. Two calls do not count:
`conversation.ask_user` once its result has `user` or `platform` trust (the
owner's answer, or the server-authored sign-in resumption), and `artifact.export`,
whose result holds only platform identifiers. ADR-0300 also exempts the platform
clock. A principal's interactive review on the selected Chase card activity
dashboard has a narrower permission for named navigation, date filters and search
after run bookkeeping; the isolated browser checks the same view and controls
again and disallows document navigation and pings during that action. Other site
paths, named consequences and other non-browser tools remain excluded.
[ADR-0386](../adr/0386-owner-read-navigation.md) permits navigation after
any other tool, each separately checked, in the
configured owner's interactive chat. Both the worker and the browser apply
`navigation_only` to clicks on links, tabs and paging or expansion buttons.
They exclude forms, typing, downloads and named consequences. The owner's
reply in a chat a schedule started counts as their interactive chat; the
schedule's own run does not
([ADR-0389](../adr/0389-contained-actions-follow-the-owners-request.md)). Only this
constraint admits the exact inert anchor placeholders listed in the ADR.
On `https://read.amazon.com/notebook` alone, the worker and runtime read
bylined book selectors in context. In an inert link, “A Report on” and
“A … Account of” in a subtitle, “Among Friends” before a subtitle, a
parenthesized publishing imprint, “Authorized Edition” or “Authorised Edition”
in the title and the given name Bill in a byline
describe the book. Every other word, label, dialog and target still goes
through the consequence checks.
The runtime also limits routed requests to GET and HEAD, blocks pings and
checks fetch and XHR against the document fence during the action, at the
first URL and at every redirect hop. Fetch and XHR from embedded frames
are refused until the action ends, because a frame in its own process escapes
the hop check. A request keeps the fence it started under, so a redirect
answered after the action is still checked against that action. The guard
starts with a browser's first such action. The card
activity permission stays closed after an outside read.
A refusal names a closed,
content-free reason, `browser.research.<reason>`. The approval record keeps it
as `research_not_covered`.

Two durable grants can also
stand in for approval, and neither is ever created through conversation text or
page content. Other unattended operation requires a standing `BrowserGrant` created
through an explicit approval surface. An interactive task may use a
`BrowserTaskGrant` that the owner creates from a `browser.act` approval card,
only inside a site scope the owner configured (ADR-0129, accepted by the owner
2026-09-25). A standing grant pins:

- tenant, principal, browser profile, agent version, and policy version;
- allowed origins and action kinds;
- optional element-role and accessible-name constraints;
- schedule or run-purpose restriction;
- creation approval, start time, expiry, and revocation state;
- exclusions that always require a fresh approval.

`BrowserGrant` is durable metadata, not a prompt or tool argument. Its id,
profile id, tenant, principal, agent version, policy version, exact origins,
action kinds, optional element-role/name constraints, optional purpose, start,
expiry, revocation, approval actor, and timestamps live in PostgreSQL. It stores
no browser material. The public grant surface requires `browser.grant.read` or
`browser.grant.write`; creation itself is the explicit authenticated approval
surface and records the authenticated principal as approver. Creation needs a
`READY` profile whose newest sign-in has a recorded outcome, and is otherwise
`409`. A model, tool, page, scheduled prompt, or ordinary conversation endpoint
cannot create, broaden, select, or revoke a grant.

Trusted run composition may pin one grant id and one profile id. Immediately
after deterministic policy returns `REQUIRE_APPROVAL` for `browser.act`, and
before an approval request is created, the pipeline may ask the standing-grant
authorizer about that already-validated action. The authorizer returns only a
typed allow/deny result and audit reason. It re-reads both profile and grant in
one tenant-scoped unit of work and requires: profile `READY`; exact principal,
profile, agent version, policy version, origin, action kind, optional role/name,
purpose, and time match; no revocation; and an expiry after the action deadline.
It then re-runs deterministic policy. A policy denial, hard exclusion, stale
revision, changed profile generation, mismatch, missing pin, or repository
failure falls back to ordinary approval or denial and never widens authority.

Payments, purchases, account recovery, password or MFA changes, permission
changes, legal acceptance, publication, destructive actions, file transfer,
and security-setting changes are represented by a closed
`BrowserActionConsequence` vocabulary. One shared, deny-biased classifier
assigns every candidate action a consequence from the element's role and each
of its label sources (accessible-name attributes, associated labels,
alternative text, button values, and visible text), its enclosing dialog's
name, a selected option, its field kind, and every path segment of its
navigation target. The worker applies it to the observation that named the
element; the isolated runtime applies it again to the live page before a
grant-authorized dispatch. A label or context that matches the exclusion
vocabulary yields a named consequence, never `routine` or `unknown`. Two
descriptive phrases do not match (ADR-0263): `updated` immediately before a
month name or abbreviation, and `report` or `reports` immediately after
`pathology`, `lab`, `laboratory`, `radiology` or `imaging`. Each text
is read as written and as displayed: in the order a right-to-left override
shows it, and with Cyrillic, Greek, and Armenian letters, Latin small capitals
and IPA letters, and the digits 0 and 1 that look like Latin letters read as
those letters. Name matching still reads English words in the DOM: a label in
another language, a lookalike letter outside that set, or a label drawn with
CSS, including a CSS bidirectional override, or with an image that has no
alternative text can defeat it, and a task grant's path prefix is then the
boundary (ADR-0129). A
standing grant can authorize only `routine` interaction, and only when every
label source reads as the same routine word; `unknown` stays hard-excluded
from it, and so is a click or key whose link target the runtime read leaves the
origin or whose element it could not bound (ADR-0263). A task grant can authorize `routine` and `unknown` interaction and no
named consequence (owner-approved 2026-09-25, ADR-0129). Every named
consequence always requires fresh approval or is denied. Page text can move an
action toward a named consequence but cannot widen a grant's scope, duration,
action cap, or field and target rules, which the isolated runtime rechecks
against the live page.

Payments, purchases, account recovery, password or MFA changes, permission
changes, legal acceptance, publication, destructive actions, file transfer,
and security-setting changes cannot be covered by a standing grant or a task
grant. Policy revalidates the profile, grant, arguments, observation revision,
and origin immediately before every action, and a grant-authorized action also
carries a dispatch constraint that the isolated runtime checks against the
live page URL and element before dispatch. Revocation takes effect at the next
action, not the next scheduled run.

### Task grants from the approval card

Task grants are offered only inside site scopes the owner configures. The
server persists the list per tenant and principal; Website Access settings
on Mac, iPhone and iPad read and edit it through `/v1/browser-task-scopes`
(ADR-0141). Each of at most sixteen unique entries is an exact public-HTTPS
origin and one nonsensitive path segment, such as
`https://www.example.com/lesson`. Adding or removing an entry takes effect
without a restart. No model tool edits the list; adding a scope does not
create a grant or replace the owner's approval of each task.

GET requires `browser.grant.read`; PUT requires `browser.grant.write` and
carries the observed revision and replacement list. Stale edits conflict;
an exact immediate replay returns the saved result without a duplicate audit.
Successful changes append `browser.task_scopes.updated` in the same transaction.
The policy row lock serializes edits with grant creation and use consumption.
Removal ends unended grants outside the new list with `scope_removed` and
an ended audit; re-adding cannot revive them. Actions authorized before removal
may finish in flight. Offers and authorization read persisted scopes, without
process caches.

`BROWSER_TASK_GRANT_SCOPES` is a one-time bootstrap seed for the configured
owner when no persisted policy exists. It never overwrites client edits or
a saved empty list. Other principals start empty. The code names no site.

A `browser.act` approval may carry a server-authored task-grant offer: the
configured scope whose origin and path prefix contain the page the pending
action was observed on, thirty minutes, and two hundred actions. The grant's
origin and prefix are the configured entry, never values taken from the page.
The owner accepts it by resolving the approval with `approve_for_task`, which
approves the pending action once and, in the same transaction, creates a
`BrowserTaskGrant`; the request repeats the offered origin and prefix and
also requires `browser.grant.write`. Nothing else creates a task grant. While
the profile's newest sign-in has no recorded outcome, the resolution is
`task_grant_unavailable` and leaves the approval pending (ADR-0128 decision
10).

A task grant is bound to the tenant, principal, session, browser profile and
its generation, agent version, policy version, origin, path prefix, creation
and expiry times, action cap, and the approval that created it. Only an
interactive top-level run can use it, in a session that carries the trusted
browser-profile binding and whose newest user message came from the owner. An
authenticated owner reply has a principal-authored seed message even when its
session originated from a schedule; the occurrence has a scheduler-authored seed.
Permission scopes alone never prove owner authorship (ADR-0172). Scheduled occurrences, inbound-surface and device-ingested input,
delegated child runs, and other sessions cannot. A session holds at most one
active task grant. Thirty minutes, two hundred actions, and 4,096 typed
characters are fixed, not configurable, and enforced by database constraints.
Each authorization consumes one use and its typed characters atomically before
dispatch.

No offer is made outside a configured scope, for a page with a sensitive path
segment, when the pending action would not itself be covered, or outside an
eligible run with a `READY` hosted profile.

A task grant covers click, select, check, press, scroll, and typing into text,
search, and multi-line fields, including `unknown`-consequence actions, and
only in a model turn whose tool calls since the owner's newest message are all
browser tools, apart from the two calls ADR-0263 exempts: an answered question
and a file export. Each grant covers typing only into an input
or a text area, not a region the page made editable; select in a select; and
check on a native check box or radio, not a choice control the page built.
Typed text is covered only when it is at most 256 characters
and contains no `@`, `://`, `www.`, run of four or more digits, or
credential-shaped value. A task grant never covers a named consequence; a
credential, one-time-code, payment, or identity field; a key press on a choice
control or a select, since an arrow key moves a radio group or a list to an
unclassified option; a disabled element; a
key press or typed text on an element that does not itself hold focus; an
unnamed element; an element with a label source the facts do not carry
whole, whose unread part could hold an excluded word; a link or form target
outside the origin or prefix or with a sensitive path segment; a download
link or file input; or a page outside the
prefix or with a sensitive path segment. Any click on an element in a form,
and Enter or Space pressed on one, counts as a submission whatever the
element's role. A path segment is sensitive when it matches the exclusion
vocabulary or names an administrative, authentication, pricing, or messaging
area. The worker checks coverage against the observation that named the
element; the isolated runtime repeats it against the live page and refuses
with `tool.browser.grant_not_applicable`. The worker decides before it
consumes a use, which is never refunded, so on a page that has not changed it
covers nothing the runtime refuses; the exceptions are what the observation
cannot show, an element that does not hold focus once focused and the options
a selection reads, and each can still cost a use.

An SVG `<use>` whose copy page script cannot see makes its element's target
opaque (ADR-0129). For a same-origin external reference, such as an icon drawn
from a site's sprite file, the isolated runtime reads the rendered copies
through Chromium's DevTools protocol, outside the page's script realm, and reads
the element again. It does so once per observation or live check, only when an
element read meets such a reference and the page holds at most 20,000
elements, since the read grows with the page (ADR-0263). A reference is inspected only
when every `<use>` naming it alone shows a loaded copy that, through nested
copies, holds no link, frame, object, embed, foreign object, image map or
animation element, within 2,048 nodes. A `<use>` naming two references vouches
for neither, and a page with any animation element inspects nothing. The
page-side read then treats an inspected reference like a fragment reference
whose target it can see. Any other external reference stays opaque, and so does
every one when the DevTools read fails. Immediately before a grant-constrained
click whose live read relied on inspected copies, the runtime runs two checks.
First, it re-reads the selected element's own external references. Each must
still lie within the references the live read relied on. The walk stops at 2,048
nodes, and a walk that passes this bound fails the check. Second, it re-inspects
the page's copies. Each relied-on copy must still be inert. If either check
fails, the runtime refuses the act with `tool.browser.grant_not_applicable` and
forgets the observation.

`browser.task_grant.created`, `tool.call.authorized` (with the grant id, use
ordinal, and the approval view of the action), and exactly one
`browser.task_grant.ended` audit each grant. The owner lists and revokes task
grants through `/v1/browser-task-grants` under `browser.grant.read` and
`browser.grant.write`. Expiry, exhaustion, revocation, supersession, profile
revocation or deletion, a new sign-in (which advances the profile generation,
ADR-0128), a changed agent or policy version, and removal of the scope end a
grant. `BROWSER_TASK_GRANTS_ENABLED` gates offers, `approve_for_task`, and the
task-grant routes.

### One approval for a request (ADR-0302)

A `browser.act` card in an owner-driven, top-level interactive run of a chat
bound to a READY Website Access login offers "Allow for this request" when the
pending action would itself be covered. The offer is stored on the approval as
`request_grant_offer`: the profile id and generation, the profile's allowed
origins and a server-authored summary. Resolving the card with
`approve_for_request` (which also needs `browser.grant.write`) approves the
action and appends `browser.request_grant.created`; that approval is the grant.
It is composed whenever research authority is (`BROWSER_RESEARCH_ENABLED` and
the bounded-scroll rule) and the provider resolves each session's profile.

`BrowserRequestGrantAuthorizer` finds the run's grant through that event and
allows an action when the run is still eligible, less than two hours have
passed since the approval was resolved, the profile is the offered one, READY,
still allows every grant origin, and has the offered generation, the agent and
policy versions match the approval's, and request coverage holds on the
observation that named the element. A changed generation is accepted only
when the profile's newest sign-in began after the approval and is the one a
`browser.authentication.resumed` event of this run names. A follow-up message
is a new run and asks again; stopping the request ends it. A follow-up read
inside the run (ADR-0324) ends the grant at that step, so the next
action asks again.

Request coverage (`request_grant_coverage`) allows routine and unknown
controls and inbound downloads on any page of the grant's origins, whatever
the path. It refuses every other named consequence, a file input or upload
wording, a sensitive field, a link or form leaving the page's origin, an
unnamed, disabled or truncated element, and text over 256 characters. After a
turn read mail, memory, knowledge, the web or any tool other than the browser,
the clock, the run's notes, arithmetic, a file export or a capture read, only a
calendar date, an amount up to 9,999,999.99, or a search of at most 40
letters, digits, spaces and `.,'-&` with at most four digits may be typed. The
dispatch constraint carries kind `request`, the origins, no prefix, the
256-character cap, whether free text is allowed, and a `not_after` no later
than the grant's end. The isolated runtime repeats the coverage on the live
page, fences documents and pings to the origins on any path during the act,
and may save one file for the act as for an individually approved click
(ADR-0294, ADR-0300). The classifier reads "account" beside activity,
statement(s), summary, details or history as naming a record.

### The browser.act approval view

The approval for `browser.act` names what will happen. Its summary holds only
server-authored words, a closed role word, and the page host and path. Its
arguments are a view, not the action: the action kind, the page origin and path
(never the query or fragment), and, quoted as website content, the page title,
element role, accessible name, the element's visible text when it differs,
the enclosing dialog name, and the chosen option; plus the key, scroll
distance, or typed text. Typed text is shown so the owner can judge it, except
that a password, one-time-code, or payment field and any credential-shaped
value are redacted; text over 512 characters carries its digest. The view never
contains the element reference or page revision. When the worker can no longer
describe the element, the view says so and makes no offer.

## Reliability and retries

Hosted composition applies an application-owned acquisition policy (ADR-0177):
at most three attempts inside one tool invocation, only for retryable
`tool.browser.provider_unavailable`. Every request retains the same principal,
profile, provider reference, run, attempt and requested lease expiry; a lost
response reattaches to the existing lease. Exponential backoff with jitter waits
0.25–0.5 seconds, then 0.5–1 second. All attempts and sleeps share the original
tool/run deadlines and cancellation; no exhausted deadline permits another
attempt. A started attempt is not cut at the call deadline: the provider keeps
it for the run attempt within its own bounds (ADR-0387). Authentication, profile contention/revocation, invalid responses and
permanent failures stop immediately. Content-free acquisition diagnostics retain
each attempt. This policy wraps only acquisition and never replays navigation,
observation, actions, uploads, renewal or closure. Existing invocation accounting
and worker crash-recovery bounds remain in force.

Browser mutation uses the existing effect-sent boundary. Once an action may
have reached the site, transport loss produces `UNCERTAIN`; the runtime does
not replay it blindly. Recovery first observes the site and applies a
workflow-specific postcondition. Only a proved-unsent or proved-idempotent
action may retry automatically.

Every action includes the page revision and opaque element reference. A stale
revision returns `tool.browser.page_changed`. Redirect loops, closed pages,
profile contention, provider loss, and session expiry have stable failure
codes. Raw provider and site error text is never persisted as a diagnostic.

## Milestone 11 scheduling integration

A scheduled browser run pins a principal, agent version, policy profile, tool
set, browser profile reference, optional standing-grant reference, budget,
deadline, and audit record. Neither the schedule nor its prompt contains
credentials or cookie material. Scheduler retries obey the browser
effect-sent/uncertainty rules and may not turn a failed write into a duplicate.

If the provider is device-local, dispatch requires matching device presence.
If it is hosted, profile availability and grant validity are checked before
the first model call. A missing device, expired profile, or absent grant is a
visible run outcome and notification, never an implicit permission expansion.

The explicit read binding is carried by `ScheduleDefinition.browser_profile_id`
and its immutable revision (ADR-0150). The authenticated schedule surface
validates the owned ready profile and the requested `browser.profile.read`
scope. Each occurrence receives that reserved session binding. The run worker
checks it before model work, without expanding the scheduler's database role;
profile or read-tool unavailability fails visibly through ordinary run outcome
accounting. Existing schedules require an explicit full-definition update.
Hosted adapters compare tenant and principal identity and require the run's
scopes and roles to be subsets of the configured owner's authority; restricted
scheduled authority does not change profile ownership.
This read integration creates no action grant. Since ADR-0172, model-callable
`schedule.create` accepts `use_website=true` to pin the current chat's trusted
profile and `browser.profile.read` dependency. Missing or unavailable access
fails visibly; the model cannot choose a profile identifier.

## Bounds and stable failures

Readable text, element count, accessible names, URLs, titles, screenshots, and
provider responses have independent byte and count ceilings. The first slice
limits readable text to 256 KiB and interactive elements to the first 256
visible ones in traversal order, chosen from at most 4,096 candidate nodes per
window. ADR-0157 defines bounded continuation and explicit terminal scan coverage.
Provider responses are validated before they enter a tool result.

Navigation and every action wait for the page to settle before the provider
observes it (ADR-0130). After a document load the provider waits for
document readiness, then for the finite application requests already in flight
at settling entry to finish, then for the document to go 300 ms without a DOM mutation
(ADR-0159); an action that starts a main-frame navigation first waits for the new
document. The whole wait is bounded by 2 seconds. Settling never fails a call:
a page still changing at the bound is observed as it is, with `bound_expired`
readiness metadata.

Before a `browser.act` click or check, Playwright checks actionability with a trial bounded by
5 seconds. A trial timeout sends no click and returns the existing
`tool.browser.element_not_found` refusal, preserving the lease and action
sequence so the agent can observe an obstructing overlay. The actual click or check
also has a 5-second bound, leaving time within the 30-second tool budget for
validation, settling, observation, and transport. No forced click or automatic
publication retry is permitted. A failure after actual dispatch remains
uncertain; the outer tool deadline also preserves non-idempotent write
uncertainty once the effect watermark is persisted.

The stable reason-code family includes:

- `tool.browser.url_disallowed`
- `tool.browser.provider_unavailable`
- `tool.browser.navigation_cancelled`
- `tool.browser.navigation_required`
- `tool.browser.profile_unavailable`
- `tool.browser.profile_not_saved`
- `tool.browser.authentication_required`
- `tool.browser.needs_user`
- `tool.browser.page_changed`
- `tool.browser.element_not_found`
- `tool.browser.region_not_actionable`
- `tool.browser.focus_required`
- `tool.browser.action_not_allowed`
- `tool.browser.grant_not_applicable`
- `tool.browser.output_invalid`
- `tool.browser.outcome_unknown`

An observation, expansion or extraction of a live browser's initial `about:blank`
page returns `tool.browser.navigation_required`, not a profile or authentication
failure. This includes a new lease after user-input suspension or a new run:
saved authentication does not preserve an open page. The fixed model message
directs ordinary `browser.navigate` to the intended allowed website URL, then
fresh observation references. The refusal retains the lease and sends no
navigation itself; it never retries an action or requests another sign-in
without authentication evidence. Closed browsers and disallowed page origins
retain their existing refusal. Diagnostics use the existing `stale_page` category.

When the runtime dismisses a beforeunload dialog and Chromium aborts navigation
while the same allowed page remains open, navigation returns
`tool.browser.navigation_cancelled`, without retry, and retains the page and
lease. The model can observe the existing draft and continue under ordinary
action approval. This does not accept the dialog, classify other transport
failures as cancellations, or change uncertain-write handling (ADR-0151).
The ephemeral Playwright provider serializes navigation, observation, actions,
uploads, and closure on one operation lock, including startup and result
validation. A concurrent dispatch cannot consume another navigation's dialog
state or mutate its page before the navigation finishes. The hosted provider
retains its existing lease-operation serialization.

## Delivery plan

1. **Contracts and read-only seam:** domain values, port, fake provider,
   `browser.navigate`, `browser.observe`, exact registration and policy checks,
   default-off composition, and persisted external-untrusted results.
2. **Isolated ephemeral provider:** Playwright adapter without persistent
   authentication, strict origin confinement, bounded semantic observations,
   scrubbed process state, and crash cleanup.
3. **Interactive actions:** revision-bound `browser.act`, ordinary approvals,
   effect-sent uncertainty, stable element handles, and controlled browser
   coverage.
4. **Profiles and login:** encrypted per-principal profile storage, interactive
   authentication surface, revocation/deletion, MFA/CAPTCHA suspension, and
   complete secret-leak tests.
5. **Standing grants:** narrowly scoped durable grants, approval UI, policy
   revalidation, expiry/revocation, and hard exclusions.
6. **Scheduler and device integration:** pinned profile/grant dispatch,
   offline handling, notifications, and retry/postcondition behavior.
7. **Evaluation and rollout:** controlled sites first, then consenting external
   services; default-off tenant rollout with policy-failure and uncertain-write
   thresholds.

## Acceptance criteria

- Normal configuration registers no browser tool and starts no browser
  process. An explicitly bound provider registers only the capabilities it
  implements.
- Navigation and observation pass schema validation and deterministic policy,
  persist bounded `EXTERNAL_UNTRUSTED` observations, and cannot authorize
  arbitrary worker egress.
- The model and durable stores never receive a password, MFA value, cookie,
  bearer token, storage value, raw DOM, or browser-profile bytes.
- Every browser profile and grant is tenant/principal scoped, revocable,
  deletable, encrypted at rest, and inaccessible through model-authored ids.
- Every redirect and action remains within the provider-bound origin policy;
  private-network, non-HTTPS, popup, download, upload, clipboard, and device
  access fail closed unless a later explicit contract authorizes them (image
  upload, ADR-0148; text-file download, ADR-0294).
- Mutating actions require explicit bounded-gesture permission (ADR-0168), a
  constrained ordinary-interaction permission (ADR-0209), an approval, a matching
  unexpired standing grant, or an unexpired, unexhausted task grant inside an owner-configured
  scope; named consequences always require fresh approval or remain denied,
  and a task grant's origin, path prefix, expiry, and exclusions are rechecked
  against the live page before dispatch.
- A stale page reference is rejected before action dispatch. A possibly sent
  non-idempotent action is never blindly retried and records an uncertain
  outcome until a postcondition resolves it.
- Authentication expiry, MFA, CAPTCHA, device absence, provider crash, invalid
  output, and revocation return stable outcomes without upstream text or secret
  leakage.
- Scheduled browser runs pin their profile and grant, revalidate before every
  action, and cannot broaden authority through prompts or page content.
- Contract, policy, isolation, persistence, integration, and adversarial
  prompt-injection suites pass before the feature is enabled for any tenant.

## Hard gates

1. **Provider contract.** The shared provider contract covers navigation,
   observation, action, and cleanup without changing the model-visible schema
   between ephemeral, hosted, and device-local placements. **M10.**
2. **Default-off composition.** With no explicitly bound provider, no browser
   tool is registered or advertised and no browser process starts. **M10.**
3. **Origin isolation.** Every initial URL, redirect, request, final URL, and
   action remains inside the exact public-HTTPS origin policy, with an audited
   deny-first egress layer beneath browser interception. **M10.**
4. **Observation trust.** Navigation and observation pass validation and
   policy, persist bounded `EXTERNAL_UNTRUSTED` results, and expose no raw DOM,
   hidden value, header, cookie, storage item, or provider diagnostic. **M10.**
5. **Action authorization.** Every `browser.act` is a serial high-risk,
   non-idempotent external write and reaches dispatch only after a valid
   approval, an exact standing grant, an exact task grant, or explicit bounded
   interaction permission under ADR-0168/ADR-0209. **M10.**
6. **Revision binding.** An action can target only the stable element handle
   from its exact observation revision; stale or mismatched references fail
   before browser dispatch. **M10.**
7. **Uncertain writes.** An action that may have reached a website records the
   effect watermark and an uncertain outcome and is never replayed blindly.
   **M10.**
8. **Profile lifecycle.** Profile metadata and provider material are
   tenant/principal scoped, encrypted, revocable, deletable, lease-invalidating,
   and inaccessible through model-authored identifiers. **M10.**
9. **Authentication boundary.** Login is a user-controlled platform ceremony;
   passwords, passkeys, MFA values, cookies, tokens, and profile bytes never
   enter model-visible or durable orchestration data, and CAPTCHA, MFA,
   reauthentication, and consent produce `needs_user`. A device ceremony's
   session reaches only the isolated service, once, through its single-use
   capability; the service accepts only cookies and storage scoped to the
   profile's origins and seals only its own verifying browser's state, only on
   its own verification. **M10.**
10. **Standing and task grants.** A standing or task grant is exact, expiring,
    revocable, policy-revalidated before every action, and unable to cover any
    named consequence. A standing grant covers only routine interaction. A task
    grant is created only from an approval card inside an owner-configured
    scope, bound to one session, capped at thirty minutes, two hundred
    actions, and 4,096 typed characters, confined to its origin and path
    prefix, and rechecked against the live page in the isolated runtime
    (ADR-0129). **M10.**

These ten registry-backed gates are the browser tranche's blocking delivery
contract. All ten resolve to executable Milestone 10 checks. Milestone 11
scheduling consumes the resulting profile and grant references but owns its own
future gates and is not part of this Milestone 10 gate area.

## Browser improvement program

ADR-0156 records the owner's instruction to implement the
[self-hosted improvement program](../browser-automation-improvement-proposal.md).
Its first construction slice requires real-browser verification and repairs
model presentation without changing action authority or provider observations.

At tool-output admission, a large successful builtin browser result is projected
as bounded valid JSON for the model. The projection retains the exact page
revision and whole element records, counts omitted elements and text bytes,
and states any omitted location/title. Prefer at least one complete control
that can fit over optional metadata and prose. If even the complete revision
and coverage cannot fit, emit an explicit whole-observation omission with no
actionable elements, never a shortened revision. Its serialized content and capture
reference fit the ordinary inline byte budget. Canonical content and the
owner-scoped full artifact remain unchanged. Projection uses only validated
result data inside the trusted pipeline; it never trusts an alternate result
supplied by a tool. The persisted projection replays without recomputation.

The projection preserves observation order and prevents broken JSON and lost
revisions. ADR-0157 adds bounded continuation through the same `browser.observe`
tool; it does not claim complete coverage of a changing page. Legacy history
retains its persisted presentation until it has a newly admitted browser result.

Observation capture publishes a revision and its handle map only after the
whole bounded result validates. Any capture or title failure, validation error,
or cancellation joins outstanding captures, releases acquired handles, and
invalidates the preceding revision. A failed observation leaves no actionable
references, continuation, or retained candidate offsets. ADR-0157 bounds handle
acquisition before the visibility scan as well.


### Bounded live expansion and synthetic component tasks (ADR-0157)

`browser.observe` version 1.7.0 accepts `{}`, or exactly one of `after` (a
current element reference, 1–128 characters) and `cursor` (a current opaque
provider continuation, 32–128 characters). Unknown fields and invalid types
are rejected before binding or dispatch. `browser.navigate` and `browser.act`
also use version 1.7.0 for their additive observation output contract. No
selector, script, offset, or profile is model selectable. An adapter without
expansion support returns `tool.browser.action_not_allowed`.

The offset-paged `browser.observe` 1.1.0 contract remains registered; the
1.0.0 contracts of `browser.observe`, `browser.navigate` and `browser.act` are
retired (ADR-0266). New chats receive 1.7.0 and its provider-bound continuations. The older
offset pages continue to fit the configured inline budget. All ephemeral
expansion and extraction calls share the page-operation lock used by navigation,
actions and uploads.

Production providers implement this optional port capability throughout the
hosted path. The authenticated observe route accepts an optional `expansion`
object; the lease is validated and its lock held before the runtime is called.
Read expansion never advances the action sequence or grants action permission.
Observation facts are cached with the new revision under the same session.
Old services may reject this additive request; workers must not silently drop it.

The trusted selector walks the main document and open shadow roots depth first,
visiting shadow children before light children. It returns at most 4,097 handles,
then the runtime checks at most 4,096 candidates and retains at most 256 visible
controls. An `after` request includes its anchor in that scan window, validates
that it is still the same connected node at its recorded position, and excludes
it from the returned controls. Removed or moved anchors fail with
`tool.browser.page_changed`. The cursor moves beyond the last selected control
or the scanned window when no visible controls exist. Candidate positions stop
at 65,536. Every result includes `coverage` with `candidate_offset`,
`scanned_candidates`, optional `next_cursor`, and `scan_limit_reached`.

The output's `next_observe` is the next request object. Context projection
continues after the last contiguous control actually exposed to the model,
including when canonical output bounding retained only a prefix. It uses the
provider cursor only after exposing the whole window, or an empty one. If an
oversized first record cannot fit, it exposes other usable records but declares
`expansion_blocked: inline_control_too_large`; it never silently skips the gap.
The full owner-scoped artifact remains available. Continuation and coverage
are included in byte accounting. The progress digest includes candidate offset
so moving through empty windows is not classified as an identical observation.

References and cursors belong to the current runtime/document and expire on
observation replacement, capture failure, close, and main-frame navigation.
Expansion publishes a fresh revision and references. A stale or foreign cursor
fails with `tool.browser.page_changed`. Cursor windows read a live DOM; edits
before the offset can repeat or omit controls, so coverage never claims a frozen
whole-page snapshot. Frames, closed shadow roots, semantic relevance ranking,
and oversized-control recovery remain outside this slice.

Control names now prefer bounded `aria-labelledby`, `aria-label`, and native
HTML label text before the existing title, placeholder, and rendered-text
fallbacks. Stored input values remain excluded; independent label facts and
live task-grant checks still apply. This is not a complete accessible-name
algorithm.

`tests/browser_task_manifest.json` defines twelve scripted component tasks,
including lessons, multilingual names, dense and hidden controls, open shadows,
a slow SPA, and forms. Drivers consume observations at 1,024 or 4,096 bytes and
follow model-visible continuation. An independent synthetic server checks the
number and payload of effects; dispatch success alone is insufficient. The
mandatory browser baseline version 2 includes per-task IDs, outcomes, operation
counts, durations, effect counts, and budgets, without page text or values.
Missing tasks or mismatched effects prevent a verified report. Model calls are
zero and live task quality and model cost remain unmeasured. This complements,
not replaces, the existing policy, isolation, and hostile-page verification.

### Content-free operation diagnostics (ADR-0158)

Terminal builtin browser tool events may carry `browser_diagnostics` version 1.
Trusted execution collects at most 64 phase summaries, in completion order,
with total elapsed milliseconds and explicit truncation. Each record has a
closed phase, placement, outcome and failure category plus bounded elapsed
milliseconds. Nested durations overlap. Provider response content, exception
text and class names, URLs, page labels, input values and secret material are
excluded by the typed contract. Collection is task-local and has no effect on
authorization, write uncertainty or retry decisions. The hosted session protocol
may return the summary as optional metadata; invalid summaries are discarded as
a whole. Existing clients and services may omit it. Existing event retention,
access and deletion rules apply; no new raw tracing or capture store is enabled.

### Aggregate browser operation report (ADR-0307)

`agent run browser-report --hours N [--json]` reads owner-scoped terminal browser
operation evidence from PostgreSQL. The default window is twenty-four hours,
with a ninety-day maximum, and the newest 10,000 completed, failed or uncertain
operations are sampled with explicit selection truncation. The four builtin
browser tools are counted; policy refusals before execution and unfinished
operations are excluded. A read-only, repeatable-read transaction has a ten-second
statement timeout. The query projects only closed labels and bounded diagnostic
metadata, never arguments, results, page content or correlation identifiers.

Whole diagnostics-v1 objects are validated before computing counts and median,
95th percentile and maximum elapsed seconds by tool/outcome and by
phase/placement/outcome/failure. Missing, invalid, oversized and truncated
metadata are counted explicitly. Each diagnostic object is limited to 16 KiB.
Nested phase durations overlap and are not added into operation wall time.
Empty traffic supplies no success claim. Existing event retention and deletion
remain authoritative; this adds no metrics service or new capture store.

### Live browser phase progress (ADR-0306)

The phase collector also offers up to 128 version-1 progress updates with a
closed phase and placement and bounded elapsed milliseconds. Nested phases
restore their parent on exit. A single pending update is replaced by newer
progress so slow consumers cannot block browser work.

Authenticated hosted callers opt in with Accept
`application/vnd.veetbot.browser-progress+ndjson`. Each newline-delimited record
is either `progress` with the validated record or one final `result` with the
original status and JSON body. Ordinary JSON remains supported. Stream parsing
bounds bytes and record count and requires the terminal result; missing or
malformed results follow existing provider failure and uncertain-effect rules.
Disconnect cancels and joins the operation. Upload uses the same diagnostics.

The worker publishes `tool.call.progress` through the existing transient run
stream, with run and call identity supplied by trusted execution. Publishing is
bounded, best effort and stopped before the terminal event. Native clients show
fixed phase labels only for a matching running browser call, then clear them on
its terminal event. Progress cannot supply task results or authorization. The
terminal diagnostics remain the replayable execution record. See
[ADR-0306](../adr/0306-live-browser-progress.md).

### Bounded readiness and visible postconditions (ADR-0159)

Version 1.2.0 adds optional `readiness` (`dom_quiet` or `bound_expired`) to
navigation/action observations. Settling waits for document readiness, drains a
snapshot of at most 256 pending document, script, stylesheet, fetch and XHR
requests, then waits for 300 ms without DOM mutation within the same two-second
budget. Later requests do not extend the snapshot; failed requests finish it
and successful event streams finish at their headers without body reads. A
tracking overflow or deadline expiry reports `bound_expired`; the set resets
with a new document. A bounded page round trip before the snapshot lets initial
request events queued after DOMContentLoaded enter the set. It does not require network silence. Explicit observation does not claim a settling check.

DOM quiet includes the main document and its open shadow roots. The watcher
reconciles roots every 100 ms and immediately before reporting quiet, so a root
attached to an existing host cannot escape the check merely because attachment
does not produce a document mutation. Each iterative discovery pass visits at
most 8,192 nodes, with 65,536 visits per watcher and at most 64 open roots.
The existing navigation-race retry permits at most two watchers, sharing the
same two-second settling deadline. Exhausting any discovery limit reports
`bound_expired`; these limits never extend that deadline. Changed root membership restarts
the quiet interval, detached roots stop contributing, and completion disconnects
the observer and clears every watcher timer. Frames and closed roots remain
outside this scope. The watcher reads structure and mutation presence only,
without returning page text or treating quiet as business completion.

`browser.observe` may instead accept `wait_for`; `browser.act` may include
`postcondition`. Each is an exact visible-control predicate with nonempty role
(up to 64 characters), name (up to 1,024), optional disabled/checked booleans and
`timeout_ms` (0–5,000, default 2,000). Wait and expansion cannot be combined.
The trusted tool reads the current observation window, with at most twenty
additional observations spaced at least 250 ms apart. The predicate's deadline
and existing tool/run deadline bound all reads. After each polling delay, the
checker rechecks the remaining time and avoids starting another capture when
less time remains than twice the slowest capture of this check consumed, since
one quick capture does not show the next will be. This measured estimate
never extends the deadline; a capture that actually times out still invalidates
prior references. A result reports `satisfied`,
`ambiguous` or `not_observed`, window scope, observation count and elapsed time.
It proves only the visible predicate, not the causal effect of an action.

Exactly one role/name match must also meet the requested state. Hidden values,
selectors, scripts and frame traversal are unavailable. Cancellation of an
in-flight capture returns no stale observation. Evidence loss after dispatch
retains `outcome_unknown`; unmet predicates never prove a write was unsent.
An outer tool timeout after the browser action effect watermark is also
uncertain and non-retryable. There is no automatic action retry or target substitution. Existing approval,
grant consumption and effect watermark behavior is unchanged.

### Bounded semantic page structure (ADR-0160)

Browser tools version 1.3.0 optionally return `regions` and `region_coverage`.
Regions are visible dialogs, alerts, status messages, forms and headings,
prioritized in that order within a main-document scan of at most 8,192 nodes.
At most 32 whole records are retained; each text summary inspects at most 256
nodes and contains at most 512 characters, with explicit truncation. Hidden
subtrees and input, textarea, select and editable content do not contribute.
Frames remain outside this region scope. ADR-0308 extends region discovery and
summaries to open shadow roots, retaining the same visit, count and text bounds.
Coverage version 2 names `main_document_and_open_shadow`; legacy version 1
retains `main_document`. Composed-ancestor checks for slotted nodes share the
visit limit. A focused shadow region does not adopt assigned light nodes outside
its DOM subtree. Hidden, editable and transparent hosts or slot ancestors exclude
their content. Focus rechecks composed ancestors before capture. Closed roots
remain excluded; collection extraction has its separately versioned scope.
The existing general readable-text field and control capture are unchanged.

Both coverage versions record scope, scanned nodes, scan exhaustion and the known
omitted-region count within the scanned prefix. A bound is not whole-page
completeness. Region references bind to the enclosing revision but are evidence
identifiers only: `browser.act` and `browser.observe(after=...)` cannot use them.
Capture failures discard the entire observation as before. All region content
is external-untrusted and conveys no approval, authentication or effect proof.

Canonical byte bounding and model admission count omitted whole regions. The
model projection retains room for a usable control before optional summaries,
then favors bounded region evidence over duplicated prose. Hosted transport and
artifact replay preserve the fields; legacy observations may omit them. The
progress digest includes semantic evidence, excluding fresh opaque references.
Hosted workers advertise `X-Veetbot-Browser-Region-Coverage: 2` to receive
version-2 regions. Without that exact capability the service omits version-2
regions and their coverage from JSON and streamed responses; it never relabels
shadow coverage as version 1. Version-1 providers remain unchanged. Canonical
snapshots, ordinary page text, controls and action facts remain intact. This
keeps older workers compatible while the browser service is upgraded first,
including when application promotion fails and older workers continue running.
Workers likewise advertise `X-Veetbot-Browser-Read-Navigation: 1` to receive
the `inert_link` and `read_navigation` facts (ADR-0386), which the service
otherwise omits. A worker sends `navigation_only` only after a page's facts
carry `read_navigation`; with an older service the click keeps its ordinary
approval.

### Deterministic collection extraction (ADR-0161)

Browser tools version 1.4.0 add `browser.observe(extract=...)`, exclusive with
wait/continuation. The request names the current revision, collection kind
(table/list/form), visible index 0–15, one to eight named primitive typed columns
and a 1–50 row limit. This reads the current collection at that position; it does
not promise that a dynamic site's collection kept its identity. A stale or
foreign revision fails before capture. A successful read replaces the ordinary
observation and its action references, adding revision-bound evidence references
that cannot be used for actions or expansion.

The optional provider capability uses the existing hosted observe route, lease,
lock and origin binding. It does not dispatch or consume action authority.
Capture failure/cancellation uses atomic cleanup; unsupported adapters refuse.
Collection discovery scans at most 8,192 nodes; row discovery at
most 4,096 descendants. Pinned observe versions 1.7.0 and 1.8.0 exclude shadow
roots. Requested cell
summaries inspect at most 256 nodes and retain 256 UTF-16 code units without
splitting a character. Hidden and editable values are excluded. Table spanning
cells are unsupported; lists expose text; forms expose label, role, disabled,
checked and required columns, never entered or selected values.

Results retain bounded source text and typed values, explicit missing/invalid/
truncated statuses and row schema validity. Required missing and all invalid or
truncated cells invalidate the row. Numeric conversion is locale-independent,
finite and bounded to exact JSON integers; only true/false booleans are coerced.
Schema validity conveys neither truth nor action completion. Collection and
row scan bounds, row limits and known omissions are reported. The 64 KiB
extraction ceiling and smaller model budgets drop whole rows with counts;
otherwise the whole extraction is explicitly omitted. In extraction mode,
requested rows precede optional controls, regions and ordinary prose, with exact
revision, coverage, untrusted framing and durable artifact/replay preserved.
Fresh reference bytes never count as progress.

[ADR-0369](../adr/0369-bounded-browser-collection-labels.md) improves the existing
informational `source_name`: prefer declared `aria-labelledby`, then declared
`aria-label`, then a single direct caption on a native table. Never substitute
row contents or an arbitrary collection-text prefix. Retain only a whole,
whitespace-normalized label of at most 256 UTF-16 units; empty, unavailable,
private or clipped evidence yields an empty name. An unusable declared ARIA
attribute cannot fall back to another naming source. Resolve at most eight
references from 1,024 ID characters in the collection's own root (document only
for pinned document-scope reads). Every reference must resolve and contribute
complete eligible text, with collection/label ancestor checks and summaries sharing
256 node visits. Composed hidden/editable ancestors remain excluded even for
document-only reads, without widening their text scope. A native caption search
must finish within 256 direct child nodes and find exactly one caption;
its summary retains the same privacy and text bounds. Article names stay empty.
This is a bounded display label, not the full accessible-name algorithm or proof
of stable identity. The wire shape, versions, visible-index selection, row checks
and action authority are unchanged. Retained results and older providers may
still carry the previous summary; no workflow may treat the name as identity.

Under ADR-0311, `browser.observe` 1.9.0 automatically includes main-document open
shadow roots for table/list/form extraction. Its trusted request names
`main_document_and_open_shadow`; no model-authored scope is accepted. Result
version 2 reports that scope, while version 1 retains the document-only scopes.
The provider boundary rejects a result from a different scope. Pinned older
tools send their unchanged document-only requests, omitting the new scope field
on the hosted wire. Older services may refuse a widened request; they cannot
silently narrow it. Article extraction retains its document-only scope. Row
completion predicates remain document-only until the tool versions introduced
by ADR-0313 below.

Collection, row and cell walks visit shadow children before light children;
composed-ancestor checks share their existing visit ceilings. Hidden, transparent
and editable hosts and slot ancestors cannot supply content. A form may retain
an editor's own metadata but never reads its descendants as additional rows.
Referenced form labels resolve inside the control's own root, with their
ancestor checks sharing the cell budget. This remains DOM-subtree extraction:
assigned light nodes outside a shadow collection's subtree are not adopted as
rows. Frames, closed roots and nested collections are excluded. Wider indexes
still describe the currently visible collection, not stable identity.

[ADR-0371](../adr/0371-extraction-privacy-across-pinned-scopes.md) applies the
same composed-ancestor privacy checks to pinned document-only extraction and
articles, without widening their content traversal or ID-resolution scope.
Collection, row, cell, summary, form-label and timestamp-link walks charge those
checks to their existing budgets. Hidden, transparent and editable slot
ancestors cannot supply evidence, including positional cells or article links.
Every form reader prunes editor descendants; legacy metadata row kinds remain
unchanged. Exhausted scans retain explicit limits/truncation or missing links.
Previously misclassified private slotted content no longer consumes a visible
collection or cell index. Schemas, versions, references and approvals remain
unchanged; retained observations and older providers are not rewritten.

### Bounded readable snapshots (ADR-0162)

Version 1.5.0 replaces whole-body readable-text acquisition with a filtered,
iterative collector inspired by Stagehand's snapshot-before-inference design.
Read the main document and open shadow roots, excluding frames and closed roots.
Visit at most 8,192 nodes, inspect 262,144 UTF-16 text units and emit at most
256 KiB of UTF-8. Hidden, ARIA-hidden and editable subtrees, input/textarea/select
values, custom editable roles, scripts and embedded documents supply no text.

To preserve ADR-0148 draft continuation, an individually approved rich-text type
may retain one submitted value (at most 4,096 characters) in the runtime until
closure, replacement or loss of its live binding. An observation may echo this
already-known value as `Confirmed submitted draft` only after a boolean check
that the same visible, non-credential editor in the same document still renders
exactly that value. The comparison bounds the editor to 256 nodes and 4,096 text
units before rendering; no editable page text crosses the browser boundary.
A focused read outside the editor omits a still-valid receipt without clearing it.
Hidden, changed, oversized or credential editors invalidate the receipt, which
cannot later reappear. The confirmation fits within the existing 256 KiB text
ceiling or is omitted. It does not expose pre-existing drafts, read other input
values, authorize publication or prove that a server accepted a submission.
Normalize whitespace while preserving block and table-cell boundaries and
adjacent inline text. Do not duplicate slotted content or split Unicode.

Optional `text_coverage` version 1 carries scope, scanned nodes and text units,
node/text limit flags, and known bytes omitted by canonical bounding. Model
projection preserves it alongside its separate omission count, or explicitly
omits the whole observation when essential metadata cannot fit. Its compact
model view retains text/region scope/version and uses typed defaults for absent
false flags, null cursors and zero text-omission counts in provider coverage.
For observations supporting continuation, reserve the first control that can
fit after removing optional location/title context before admitting that context
or prose, keeping prefix discovery usable. Hosted transport and replay retain it; legacy providers may omit it. Limits describe incomplete
evidence, never absence. Failed capture invalidates handles and revision through
the existing cleanup; action authority and control continuation are unchanged.

### Focus and bounded recovery (ADR-0163)

`browser.observe` accepts `region_ref` and `expected_revision`, with optional
`text_offset`, exclusively of other modes. A current semantic reference selects
one stable main-document region. Focused controls and text share that region;
control expansion retains it. `focus` metadata identifies the current region,
byte offset and captured text size. `next_text` advances only over text actually
returned, including when the model budget is smaller than the canonical result.
Text continuation rechecks unchanged captured text. Detached regions, stale
revisions and changed continuation text fail with `tool.browser.page_changed`.
Main and section regions are discoverable; active dialog controls precede general
navigation. Existing node, candidate, UTF-8, privacy and origin limits apply.

Dialog priority also traverses open shadow roots, using the same bounded,
iterative walk as semantic regions. Its 8,192-visit discovery budget includes
composed-ancestor checks for assigned slots; hidden, transparent and editable
ancestors cannot promote a dialog. The first eligible dialog's shadow and light
children precede ordinary controls, without duplicates across continuation.
Dialogs beyond the priority scan remain eligible for ordinary control discovery;
ranking is not a claim that no other dialog exists. A changed ordering must still
pass the existing continuation-anchor check. Explicit region focus includes the
focused root's own open shadow children and retains its own scope instead of
promoting a dialog outside it. Frames and closed roots remain excluded.

Tool guidance distinguishes action references (`elements[].ref`, including for
scroll) from read-only region references (`regions[].ref`). The first focused
read omits `text_offset` or uses zero; continuation copies the returned
`next_text` request rather than guessing an offset. When the session-scoped
cached observation proves that a current action reference is a region, the tool
refuses with `tool.browser.region_not_actionable` before browser dispatch. A
nonzero offset for a known current region without matching focus similarly
returns `tool.browser.focus_required` before a read is dispatched. Both are
non-retryable argument failures with fixed corrective messages; they preserve
the snapshot and do not consume an automatic stale-page recovery read. Providers
without the optional snapshot capability retain their existing checks. Stale or
unknown references still reach the provider's revision and target fences. These
corrections neither choose another target nor replay an action, and do not alter
the executor's conservative pre-tool effect watermark or authentication checks.

A stale observation failure permits one separately audited fresh read, at most
three automatic recovery reads per run, within tool and run budgets and deadlines.
When a worker recovers a dispatched `browser.act` whose outcome was never recorded,
it uses one of these reads to inspect the page. The invocation stays uncertain.
Recovery never permits action replay. The original failure remains visible alongside
any fresh read evidence. Authentication challenges discard references and require
owner-controlled sign-in. The runtime may suspend for that owner action twice;
the failed call is already complete and is not replayed on resume. Existing
profile generation checks invalidate old leases, approvals and grants. Uncertain
writes retain `tool.browser.outcome_unknown` and are never automatically resent. The
sign-in question's `run.waiting_for_user` suspension carries `sign_in`, with
`browser_profile_id`, `origin` and `expires_at` from the trusted wait when one exists, and the
app shows a sign-in card in place of a question card (ADR-0280). This also
applies when an approved action resumes or a workflow encounters the prompt.
The runtime records the pending sign-in call ID in the checkpoint so a model's
question cannot select the card by copying the wording or the call ID prefix.
For a pending sign-in saved before this marker existed, resume checks the
unbound wait and its profile generation against the saved episode. It restores
the marker only for the exact question in the run's runtime-authored browser
recovery event. A later memory preparation does not change the pending call.
The usual ceremony, expiry and authority checks still apply.

For small model budgets, retain coverage scope/version, limit flags and omission
counts inline. Scan counters stay in the canonical artifact with
`diagnostics_in_artifact: true`; this amends ADR-0162's counter projection only.
Reserve a compact region label so the next focused read remains discoverable.
Focused model output names `coverage.scope: focused_region`; full range metadata
remains canonical and `next_text` uses the current opaque text cursor and admitted
byte count. Cursor rotation binds every continuation to the latest observation.
A sign-in challenge after an already dispatched action returns `interruption:
needs_user` without controls and can suspend the run; it does not prove the write
completed. `browser.act` records that case as `outcome_unknown` with a fixed,
content-free sign-in marker; the runtime may ask the owner without retrying it.
CAPTCHA detection excludes the passive reCAPTCHA badge and its descendants;
credential fields still interrupt there. Detection is bounded negative evidence, not
positive login verification.

Challenge detection also traverses open shadow roots in the main document.
Its 8,192-visit budget includes composed-ancestor checks, including assigned
slots, so hidden hosts or slot ancestors cannot create a visible challenge.
Passkey, verification-code, MFA and consent wording is read only from visible,
noneditable text in a form, dialog or button context, including corresponding
ARIA roles across shadow boundaries; each text read retains the 512-unit bound.
Password and OTP checks inspect field metadata, never values. The passive badge
exception follows composed ancestry and still cannot suppress credential fields.
Closed roots are not inspected; ADR-0288's separate frame-credential check is
unchanged. Exhaustion or no match is not positive authentication evidence.
Existing pre-dispatch refusal, reference invalidation and post-dispatch
`outcome_unknown` handling remain unchanged.

### Autonomous verification and continuation (ADR-0164)

The owner-authorized minimal-user-involvement tranche extends visible conditions
with positive rendered text, exact location, semantic regions and typed rows.
Success and optional failure predicates share one bounded read budget; conflicting
evidence remains ambiguous. Missing evidence cannot authorize a repeated write.
Site authentication definitions are maintained and versioned by the trusted
implementation, never supplied by page content. Positive protected-state checks
and the existing challenge guard determine readiness; valid sessions are reused.

Authentication waits retain the trusted run/profile/generation binding. A
verified service outcome may resolve the matching wait and queue a fresh read
without a user reply. The authentication record and its profile update share
one timestamp, so a real clock cannot make verified evidence appear stale.
Resolution is durable and idempotent, preserves cancellation
and run limits, and never transfers a grant across a sign-in generation. Ordinary
recovery and workflow steps use the same authorization and effect pipeline.
Repeated notices of one blocker are consolidated; unresolved work ends with a
truthful bounded outcome. The detailed decisions are in
[ADR-0164](../adr/0164-browser-autonomy-and-verified-resumption.md).

Completion conditions accept exactly one legacy role/name predicate or an
`evidence` predicate: one complete normalized rendered-text line, one complete
semantic region, an exact public HTTPS URL, or a unique schema-valid collection
row with typed expected cells. A simple `failure_evidence` predicate may accompany
success. Conflicting predicates or duplicate matches are ambiguous; hidden,
truncated or absent evidence cannot prove completion. Row checks use fresh
revision-bound extraction. A stale verification read permits one fresh capture
within the shared five-second/21-read limit, never another action. Condition
status, rather than unrelated page churn, drives repeated-wait detection.

Under [ADR-0313](../adr/0313-open-shadow-browser-completion.md), observe 1.10.0
and act 1.9.0 select `main_document_and_open_shadow` for row predicates and return
version-2 extraction evidence. Pinned earlier versions retain document-only
scope; workflow calls follow their run's tool pins. The tool selects scope;
model arguments cannot override it. Evidence must match scope as well as revision, collection
kind/index, fields and row limit, including when checking a cached zero-timeout
observation. Fresh reads and stale-revision recovery preserve that scope through
the existing provider boundary; a mismatched or unsupported response refuses
rather than silently narrowing. The new act output schema admits the widened
extraction alongside the existing saved-file result. Polling limits, privacy,
authentication interrupts and non-retryable uncertain effects are unchanged.

Authentication interrupts completion polling immediately, including row extraction
and its fresh-observation recovery. An interrupted observation cannot satisfy
even a matching legacy control predicate or start another verification read.
After an action was dispatched, `needs_user` or `authentication_required` during
verification retains the non-retryable `outcome_unknown` result and the existing
trusted sign-in interruption marker. The ordinary suspension path may then ask
for sign-in without treating the action as unsent or replaying it. Other read
failures remain uncertain without inventing an authentication requirement.

The isolated service optionally loads `BROWSER_PROFILE_VERIFICATION_FILE`, a
private absolute mode-0600 JSON file of at most 64 KiB. Its version-1 `sites`
catalog contains at most 32 closed definitions: `id`, `version`, `profile_id`,
`origin`, `protected_path`, positive text/region `ready` evidence and exact region
or account-control `account` evidence (ADR-0175). A control binds exact button/link
`role`, accessible `name` and normalized visible `text` (at most 256 characters).
It requires a unique control in the observation and matching-revision private
facts with complete labels and field kind `none`; editable, missing, stale,
truncated and duplicate evidence fails closed. Account text elsewhere on the page
does not qualify. An interrupted observation cannot confirm readiness.
Each profile has one definition. The protected path is a
literal path, not a selector, script, credential or permission. Both device and
remote sign-in compare isolated signed-in and empty-session loads. A configured
site must show the intended account and protected state only in the signed-in
load. Stored configured sessions undergo another protected-page and account
check within the configured verification budget (30 seconds by default), clamped
to the remaining lease lifetime, before lease publication. This lease check, like the
signed-in copy of a sign-in, waits at most three seconds for the page's requests. If some are still open, the page is
read until it shows the exact ready and account evidence, and a sign-in or security
challenge, another path or another origin refuses it; the budget still bounds the
whole check. The signed-out control keeps the full wait (ADR-0388). The enclosing tool/run
deadlines still apply. Wrong accounts and public-page matches fail closed.
Lease startup and protected-page verification reserve capacity and exclude other
acquisitions for that profile without holding the service-wide admission lock.
Publication rechecks the profile identity, revocation and deadline; failure or
cancellation releases capacity only after the runtime closes.
After this verification, navigation to the configured bare
origin opens its protected path (ADR-0229). Only an empty or slash path without
query or fragment qualifies; explicit routes and other origins retain their
meaning. Repeated bare-origin requests use the same entrypoint, so a retry cannot
fall through to a sign-out route. The target remains private trusted configuration and
the returned observation describes the actual destination. Unconfigured profiles
retain ordinary navigation and the `navigation_required` recovery above.
Readiness is recorded only after sealing succeeds. An older ceremony cannot
change a profile once a newer ceremony exists.

`runtime/browser-workflows.yaml` is a closed version-1 catalog of reviewed
definitions. A recipe binds ID/version, exact origin, explicit task-intent
phrases, at most 16 navigate/observe/act/extract or finite collection steps and a maximum 900-second
duration. Selection requires one unambiguous matching owner request and a ready
selected profile. Actions require unique fresh role/name targets and a positive
postcondition. Every tool call uses normal validation, policy, approvals, current
budgets, cancellation and invocation persistence. Recipe/profile/agent/policy
bindings and verified progress survive suspension; generation changes invalidate
pending actions. An uncertain dispatched action gets read-only reconciliation,
then a verified or explicitly unverified stop. Final reporting cannot issue more
tools. The workflow cap is 64 calls and reserves one ordinary run step for the
report. These are ceilings, not additional budget allowances. A reached ceiling
refuses pending dispatch and every new call; an observation the last admitted
call already returned is still read, so a recipe whose final check used that
call can report `verified`.

[ADR-0328](../adr/0328-browser-workflow-capability-preflight.md) checks the single
unambiguous intent/origin match against the run's pinned advertised and deferred
tools before creating workflow state or making a call. Every required name and
argument shape must be supported, including literal extraction fields/limits,
region focus and read-only action reconciliation. The existing local argument
validator, injected by bootstrap into the workflow runner, checks non-executed
reference/revision placeholders and reviewed values;
it does not call a provider or decide authorization. All declared branch steps
are checked. Feed collection uses the same capability check for its article
extraction and bounded scroll shapes. An incompatible recipe returns to ordinary
planning with no partial execution or report-only restriction. Capability
differences never disambiguate matching intents. Started workflows retain their
existing resume and binding rules, and actual calls still revalidate current
policy, schemas, budgets, revisions and approvals.

A navigation step may declare an optional `postcondition`
([ADR-0347](../adr/0347-browser-workflow-navigation-verification.md)). After a
successful, uninterrupted, same-origin navigation, a separate ordinary
`browser.observe(wait_for=...)` in the persisted `verify_navigation` phase must
return satisfied evidence before the step completes or later work begins.
Declared positive failure stops as `observed_failure`; missing/conflicting or
failed verification stops `unverified`, with authentication retaining its existing
suspension and verified resumption. A same-origin redirect or quiet page is not
itself proof of the expected destination state. The read uses the existing
five-second/21-read bound and ordinary workflow/run budgets; it cannot retry a
navigation on verification failure or replay earlier actions. A generation change
restarts only unfinished reading, preserving completed steps. An already-queued
sign-in recovery navigation may supply that fresh load only when its URL exactly
matches the unfinished reviewed navigation; it still needs verification. Preflight
checks the pinned wait capability even for navigation-only recipes. Omitted conditions
preserve legacy behavior and identities; no public schema or deployed recipe changes.

An action directly after that navigation repeats the wait in its first target
read. The runner proposes the action only from an observation that itself
reports the condition `satisfied`, so the action's revision names a capture
where the reviewed evidence held. A page that changed since verification stops
as `observed_failure` or `unverified` before approval or dispatch, with no
further call. A branch that skipped the navigation carries no requirement, and
the wait is never repeated once the action is sent.

By default only that first window carries the evidence, so the action takes its
target from it alone. A focus or continuation read is a fresh capture of the live
page: the provider ties it to the capture before it (the exact revision for
`region_ref`, a reference or cursor only the latest capture issued for `after`
and `cursor`) and to the same document, counting history moves, but compares no
page content. Every pinned `browser.observe` version rejects `wait_for` combined
with a continuation, so a later window cannot repeat the wait. The runner
therefore issues no focus or continuation read for this action. A target beyond
the first control window stops as `target_not_observed`, and a `target_region`
action stops as `unverified` once its region is matched, both before approval.
That is the cost: such targets cannot be acted on directly after a conditioned
navigation. No deployed recipe declares a navigation condition, and actions in
any other position keep their later windows. ADR-0350 adds the reviewed opt-in
below; carrying evidence without rechecking or extracting rows in another capture
remains outside that contract.

Under [ADR-0350](../adr/0350-recheck-browser-destinations-in-target-windows.md),
an action directly after a conditioned navigation may declare the strict boolean
`recheck_destination: true`. Later focus and advertised control continuations then
use their ordinary tool arguments. Before accepting each returned window's target,
region or next continuation, the runner checks the destination against that
window's content using the same pure evaluator as ordinary completion checks.
A condition-status field or earlier capture cannot stand in for current evidence.
Missing/conflicting evidence stops `unverified`; declared failure stops
`observed_failure`, before approval. No local check polls or captures again.
Only complete text, non-truncated regions, exact locations and unique control/state
predicates qualify; opted-in recipes with typed-row destination conditions are
rejected because extraction would require separate evidence. A marker outside the
returned window cannot be inferred. The same four-window allowance, approvals,
revision fences, budgets and non-replay rules apply. Later checks require text
coverage for text success/failure predicates and refuse location predicates when
the returned URL occupies at least 4,093 UTF-8 bytes, because the 4,096-byte
projection may have clipped a partial character without reporting truncation.
Default false preserves
existing recipe identities and the conservative stop; true changes the binding.
Branches that skipped navigation keep their existing behavior. No public schema
or deployed recipe changes.

An action's optional `precondition` requests a bounded readiness wait before
target discovery ([ADR-0333](../adr/0333-browser-workflow-action-readiness.md)).
The runner queues an ordinary `browser.observe(wait_for=...)`; only `satisfied`
evidence from an uninterrupted same-origin result permits a separate fresh target
read. Declared failure stops as `observed_failure`; missing, conflicting or
unsuccessful evidence stops as
`unverified`, before approval or dispatch. The wait spends existing time, read,
call and step budgets without completing the action or changing its four-window
target allowance. Region targeting, current authorization and postcondition
reconciliation remain unchanged. Readiness is not a persistent invariant or
authorization: actual dispatch still uses fresh target and revision checks.
Pinned-capability preflight validates the readiness arguments, and omitted
preconditions preserve existing recipe identities. No deployed recipe changes.

[ADR-0390](../adr/0390-recheck-browser-action-preconditions.md) adds the
action-only strict boolean `recheck_precondition`. True requires an existing
`precondition` and binds the recipe definition. Omission or false preserves
legacy behavior and identity. After the preliminary wait, check the condition
against each target observation before selecting a region, requesting another
window or proposing an action. Apply ADR-0350's projected evidence rules to
the current window. A marker outside that window cannot satisfy the check.
Typed-row conditions require a separate capture and are excluded for this
option. Any navigation destination check runs first and remains independent.
Declared failure alone stops as `observed_failure`. Missing, conflicting or
ambiguous evidence stops as `unverified`. This adds no reads, retries or
authority and leaves post-dispatch reconciliation unchanged.

[ADR-0409](../adr/0409-recheck-browser-preconditions-on-completion.md)
adds the action-only strict boolean `recheck_precondition_on_completion`.
True requires `recheck_precondition: true` and binds the recipe definition.
Omission or false preserves existing behavior and identity. Use this for
evidence expected to persist through the action, such as an account name.
Require the same projected precondition to be satisfied in the capture
that supplies the action outcome, whether returned directly or read during
ordinary reconciliation. Even positive precondition failure at this point
leaves the sent action `unverified`. The runner cannot attribute either
success or rejection to the intended account. This check adds no reads
or retries and grants no authority to repeat the action.

[ADR-0410](../adr/0410-recheck-browser-destinations-on-completion.md)
adds the action-only strict boolean `recheck_destination_on_completion`.
True binds the recipe and requires destination evidence during target
discovery on every reachable path. Either the action uses `recheck_destination`
and follows its conditioned navigation directly, or it uses `recheck_branch`
and every incoming observation uses `recheck_destination`. Reject unreachable
actions and paths that bypass the corresponding navigation.

Before accepting a direct or reconciled outcome, check the destination
against the same projected capture under ADR-0350. For a branch, validate
the checkpointed edge and use its source observation's navigation. The
action may change the state that selected the branch. Only the destination
must persist from that decision. Any independent completion precondition
still applies. Missing or inconsistent routing evidence and any destination
result other than `satisfied` leave the action `unverified`, without further
reads, rerouting or replay. Omission and false preserve existing behavior
and identity.

A successful, uninterrupted same-origin result with a declared positive failure
condition ends an unbranched observe/action step as `observed_failure`, including
read-only reconciliation after response loss. An action response already carrying
that evidence needs no further reconciliation read. Missing, conflicting or
undeclared failure evidence remains `unverified`. Neither outcome advances the
failed step, runs later actions, clears a sent effect or permits replay; both
retain tool-free reporting from the existing evidence. Explicit observe branches
retain their separate forward-only routing contract below.

With ADR-0324 follow-ups, the runner checks for held owner input before proposing
another tool call and before a verified stop. It checkpoints `status: steered`
and returns to the ordinary run loop, which consumes the inbox, ends single-request
consent and plans with the new instruction. Completed steps and bounded feed
evidence remain in working state. A retired recipe cannot restart on a later
approval resume, even if its catalog or profile binding changed. The handoff does
not reset budgets or tools, create a second run, or resolve an approval.

Pending approved calls finish through their existing pipeline. An action or feed
scroll already dispatched retains its read-only reconciliation before handoff;
uncertain or unverified outcomes keep the report-only stop, leaving unread
follow-ups to ADR-0324's terminal settlement. No tool call is abandoned or replayed,
and a follow-up never appears between a call and its result. The retirement
checkpoint precedes inbox consumption so a restart cannot resume the old recipe
after consuming the new direction.

An extraction step first queues its own ordinary `browser.observe` and persists
the `before_extract` phase. Only that successful, uninterrupted, same-origin
result supplies the extraction revision; conversation history cannot substitute
for this read. The extraction is a second separately audited call. The preliminary
read does not complete the step. Missing, invalid or stale extraction evidence
stops unverified by default; the existing bounded recovery read cannot retry
extraction or replay an earlier action. ADR-0365 adds the reviewed opt-in below.
Generation changes restart the unfinished read through
the existing workflow binding checks. Both calls spend the existing workflow and
run budgets, and final reporting retains the extraction's bounded coverage.

[ADR-0399](../adr/0399-recheck-browser-destinations-during-extraction.md)
extends `recheck_destination` to extractions. True requires a reachable
extraction whose only incoming step is the immediately preceding navigation
with a postcondition evaluable under ADR-0350. Reject paths that bypass
that navigation and typed-row destinations. Require the destination in
the preliminary read before requesting rows and in the returned capture
before accepting them, including on stale recovery. A declared failure
stops as `observed_failure`. Missing, clipped, ambiguous or conflicting
evidence stops as `unverified`. These checks use the existing observations
and leave readiness and row checks independent. The strict boolean defaults
to false. Only true changes the definition digest.

[ADR-0382](../adr/0382-browser-workflow-extraction-readiness.md) lets an
extraction declare `wait_before_extract`. Its existing preliminary read uses
the reviewed `wait_for` condition, including on a stale retry or restart after
verified sign-in. Preflight checks the literal wait against the pinned tool.
Only `satisfied` permits extraction at the final observed revision. A declared
failure stops as `observed_failure`, and missing or conflicting evidence stops
as `unverified`. The wait retains the five-second and 21-read bounds. Even a
typed-row wait cannot complete the step or select a branch. The separate
extraction must pass its own acceptance checks. No additional workflow call
or retry allowance is introduced. Omission or null preserves existing recipe
identity and behavior. Configured waits bind the definition.

[ADR-0383](../adr/0383-recheck-browser-extraction-readiness.md) adds the
extraction-only strict boolean `recheck_readiness`. True requires
`wait_before_extract` and binds the recipe definition. Omission or false
preserves existing behavior and identity. Before applying row requirements
or branching, evaluate the same condition once against the bounded observation
that returned the valid extraction, including on a stale retry. Ignore earlier
evidence and any condition flag on the extraction. A declared failure alone
stops as `observed_failure`. Missing, ambiguous or conflicting evidence stops
as `unverified`. A typed-row recheck requires matching collection kind, index,
ordered field definitions and row limit, and disallows a zero maximum.
Use the extraction's validated scope. This adds no read, polling or retry.

[ADR-0365](../adr/0365-bounded-stale-workflow-extraction-recovery.md) adds the
extraction-only strict boolean `retry_stale`, default false. A failed extraction
with `tool.browser.page_changed` may receive one fresh ordinary observation and
one extraction retry using that result's revision. The successful recovery read
must remain uninterrupted and on the recipe origin. The used step is persisted
before dispatch and survives resume and generation changes. Recovery consumes
the existing three-read run-wide allowance and all ordinary time, step and call
budgets; cancellation and owner steering can stop it. This replaces generic stale
recovery for opted-in extraction reads, never stacking another read after a failed
recovery observation or second stale extraction. Only an extraction failure can
start the retry; an unsuccessful preliminary read still stops. Invalid, missing,
insufficient or conflicting results and other errors do not trigger it. All
extraction acceptance and branch checks apply to the retried result. No action,
reconciliation or earlier completed step is replayed. Omitted/false settings
preserve legacy identities; true binds the definition. No deployed recipe changes.

[ADR-0334](../adr/0334-browser-workflow-extraction-requirements.md) adds optional
extraction-only `minimum_rows` and `require_complete` requirements. The strict
integer minimum is between zero and the step's row limit; completeness is a
strict boolean. Defaults of zero and false preserve legacy recipe identities.
After schema validation, too few rows or, when completeness is required, any
omitted rows, source/row scan limit or byte limit stops as `insufficient_evidence`.
The step remains incomplete and later actions cannot be proposed. Invalid or
missing extraction stays `unverified`. Neither path retries or replays effects.
These are local acceptance checks, not tool arguments. Completeness covers only
the selected visible collection in the pinned scope, not hidden/virtualized data,
website truth or semantic row uniqueness. Empty collections may satisfy a zero
minimum. No public tool schema or deployed recipe changes.

[ADR-0380](../adr/0380-browser-workflow-row-counts.md) adds an optional
extraction-only `maximum_rows`, a strict integer from `minimum_rows` through
`row_limit`. Equal minimum and maximum require an exact visible count. A
maximum of zero requires a complete empty collection and excludes positive
row predicates. Any maximum requires complete coverage even with
`require_complete: false`. Excess rows or incomplete coverage stop as
`insufficient_evidence` before row matching, branching or later actions,
including after stale-read recovery. The capture limit stays unchanged.
Null or omitted maxima preserve legacy identities. Configured maxima bind
the reviewed definition.

[ADR-0381](../adr/0381-browser-workflow-distinct-rows.md) adds the optional
extraction-only `distinct_by` list. Select one to eight distinct required
fields by exact name. Each tuple of extracted typed values must be unique
across the complete visible collection, even with `require_complete: false`.
Strings compare exactly and equal numeric values match. After schema checks,
duplicates or incomplete coverage stop as `insufficient_evidence` before row
predicates, branches or later actions, including after stale-read recovery.
No rows are removed. Empty results still follow the minimum count requirement.
The list binds the reviewed recipe. Omission or null preserves its identity.

[ADR-0403](../adr/0403-verify-expected-browser-keys.md) adds optional
`expected_keys` to extractions with `distinct_by`. Each mapping supplies
exactly the named key fields using their required types. Require one to
50 unique keys within the extraction's count and capture bounds. Every
key must agree with any shared `all_rows_match` values. Expected, failure
and rechecked readiness rows must refer to listed keys. Match the complete
visible set in the current extraction regardless of row or field order.
Missing, extra, substituted or duplicate keys and incomplete coverage stop
as `insufficient_evidence` before branching or proposing a later action,
including on a stale retry. Invalid rows remain `unverified`. The list
binds the recipe definition. Omission or null preserves its identity.

[ADR-0404](../adr/0404-check-values-on-specific-browser-rows.md) adds optional
`required_rows` to reviewed extractions with `distinct_by`. Each of one to
50 mappings specifies a unique key and may specify further required fields.
Validate values against the extraction types. Reject keys outside any
`expected_keys`, conflicts with `all_rows_match`, and requirements incompatible
with the row limit, maximum, expected row, failure row or rechecked readiness
row. Count required and rechecked readiness keys together, then check each
branch separately against the remaining capacity. Shared keys count once.
Extra records are allowed within the other constraints. Require complete
coverage and match each mapping on a single row in the current capture,
including after stale recovery. A missing key or mismatched value stops as
`insufficient_evidence` before branching or requesting approval. Invalid
rows remain `unverified`. Configured mappings bind the reviewed definition.
Omission and null preserve its identity.

[ADR-0401](../adr/0401-require-values-in-every-browser-row.md) lets an
extraction declare `all_rows_match`. Supply one to eight distinct required
fields with typed values using the same field format as `expected_row`.
These may be a subset of the extraction fields, in any order. Each definition
must match its named field exactly. Reject a zero maximum and conflicting
expected, failure or rechecked readiness rows. Require a nonempty, complete
visible collection even when `require_complete` is false. Every row must
match every specified value. Empty, partial or mismatched results stop as
`insufficient_evidence` before branching or proposing another action,
including on stale recovery. Invalid rows remain `unverified`. Omission
or null preserves recipe identity. Configured values bind the definition.

[ADR-0354](../adr/0354-verify-expected-browser-extraction-rows.md) adds an optional
extraction-only `expected_row`: one to eight required typed fields with values,
whose definitions exactly match the extraction fields in order. Collection kind,
index and row limit come from the same step. After existing schema, count and
coverage checks, exactly one retained row must satisfy the existing typed-row
predicate in this result's revision and pinned scope. Missing or duplicate
matches stop `insufficient_evidence` before later steps; malformed extraction
remains `unverified`. No status flag or historical capture can replace the row.
Omitted/null expectations preserve legacy identities; values bind the recipe.
This local check adds no polling or calls and cannot replay earlier effects.
It proves only a unique match in returned evidence, not website truth or global
uniqueness. Completeness remains separately configurable, and later actions need
their own fresh target and current approval. ADR-0350's exclusion of typed-row
destination rechecks in later target captures is unchanged.

[ADR-0364](../adr/0364-branch-on-browser-extraction-rows.md) lets an extraction
step add `failure_row` and forward-only `branches`. Both expected and failure
rows are required to branch, must exactly match the extraction schema, and must
have distinct values. A failure row without branches is invalid. After existing
schema/count/completeness checks, evaluate both rows in that extraction's own
revision and pinned scope. Exactly one success match with no failure match
selects `satisfied`; exactly one failure match with no success match selects
`failed`. Neither match stops `insufficient_evidence`; duplicate or conflicting
matches stop `unverified`. Returned condition flags cannot choose a branch.
The ordinary persisted branch cursor, executed-step count, terminal failure,
resume fences and fresh-action approval rules below apply. No extra browser
call, polling or action-reconciliation branch is introduced. Omitted/null failure
rows preserve legacy identities; configured values and destinations bind the
recipe. These are bounded retained-row alternatives, not whole-page assertions.

[ADR-0314](../adr/0314-reviewed-browser-read-branches.md) adds optional
`branches` to reviewed observe steps with a postcondition and positive
`failure_evidence`. The closed object names `satisfied` and `failed` destinations
as strict zero-based integer indexes, strictly after the current step and at
most the recipe length. Missing or ambiguous evidence cannot choose a branch.
A destination equal to the recipe length terminates: satisfied is `verified`,
failed is explicitly `observed_failure`. No loops, selectors, expressions or
page-authored destinations are accepted. Actions and their uncertain-effect
reconciliation cannot branch. A reached action still requires a fresh target
and the ordinary current policy/approval path.

A branch checkpoints `next_step` and its source/status/destination before further
work. `completed_steps` counts executed steps, never skipped ones. Legacy state
without `next_step` keeps its sequential cursor. Resume and generation changes
preserve the selected cursor while retaining all existing action fences and
budgets. Omitted branch fields do not change legacy definition digests; branch
changes do. The existing catalog is unchanged and no new site recipe is activated.
This is bounded execution construction, not broader live workflow acceptance.

[ADR-0391](../adr/0391-recheck-browser-branches-before-actions.md) adds the
strict boolean `recheck_branch` for actions. True requires a reachable action
whose incoming paths all branch directly from observe steps with predicates
that can be evaluated in the target window. Typed rows are excluded. Verify
the checkpointed source, outcome and destination against the recipe. Before
using each initial, focused or continued target observation, require the same
positive outcome under ADR-0350's projected evidence rules. A `failed` branch
requires its declared failure evidence again. A changed outcome, inconclusive
evidence or inconsistent branch record stops as `unverified` without rerouting,
approval or dispatch. Action preconditions still apply. This adds no calls
or retries. True binds the definition. Omission and false preserve existing
behavior and recipe identity.

[ADR-0398](../adr/0398-recheck-browser-branches-during-extraction.md) extends
`recheck_branch` to extraction steps under the same reachability, evidence
and definition rules. Recheck the selected outcome in the preliminary read
before requesting rows and in the capture that returns them before using
the rows. Repeat both checks on a stale retry. A mismatch stops as
`unverified` and preserves the incoming branch, even when both alternatives
lead to this extraction. Readiness and row requirements remain independent.
Only an accepted extraction can select an outgoing row branch. No additional
reads or retries are permitted by the flag.

[ADR-0405](../adr/0405-recheck-browser-destinations-at-branch-decisions.md)
extends `recheck_destination` to reviewed observe steps. Every reachable
path must enter the step directly from the preceding conditioned navigation.
Reject unreachable steps and typed-row destinations. Require the destination
evidence in the current observation under ADR-0350 before completing the
read or choosing either branch, independently of the read's own wait.
A declared destination failure stops as `observed_failure`. Missing, clipped,
ambiguous or conflicting evidence stops as `unverified`. Neither chooses a
branch. If a later action or extraction declares `recheck_branch`, each
branch recheck must also confirm the source observation's opted-in destination
in that same capture. A mismatch at that point stops as `unverified` and
preserves the selected branch. No new calls or retries are added. True
binds the reviewed definition. Omitted or false preserves recipe identity.

Under [ADR-0315](../adr/0315-bounded-workflow-target-discovery.md), an action
step with no enabled exact role/name match follows only its current result's
advertised `next_observe`. A closed `after` request must name a returned control;
a cursor must match the observation's coverage. The advertised `after` takes
precedence over a later coverage cursor when only a prefix was returned. No
invented offsets, text/region continuation or fallback cursor is accepted.

Each action may request at most four target windows, including its initial
read. The step index and requested count are checkpointed before each read and
survive suspension and generation changes; a new action step gets a fresh
allowance. Existing separately audited recovery reads retain their existing
per-run cap and spend workflow/run budgets. Each successful window replaces
prior action references. One enabled exact match in the current window permits
ordinary action proposal; duplicates stop as `ambiguous_target`. Missing usable
continuation or exhausted discovery stops as `target_not_observed`, not a claim
of whole-page absence. Failed discovery never selects an older window's target.
Once dispatch begins, uncertainty only follows existing read-only reconciliation;
it cannot restart target discovery or resend the action. Public tools, live
policy/grant checks, approvals and the deployed recipe catalog are unchanged.

[ADR-0327](../adr/0327-region-scoped-browser-workflow-targets.md) lets a reviewed
action declare `target_region` with the existing closed region-evidence shape
(`kind: region`, `region_kind`, complete normalized `text`). A fresh observation
must contain exactly one matching non-truncated region; missing or duplicate
matches stop as `region_not_observed` or `ambiguous_region`. The runner then
queues ordinary `browser.observe(region_ref, expected_revision)` from that
result. Focus metadata must survive the focused result and its control
continuations; no global target fallback is allowed. The initial region read,
focus read and control expansion share the same four-window per-action budget,
persisted across resumption and generation changes. Once a target is found,
ordinary approval, fresh revision checks and read-only reconciliation apply.
The optional field is limited to action steps, changes definition identity when
present, and preserves legacy digests when omitted. No deployed recipe changes.

[ADR-0395](../adr/0395-recheck-browser-workflow-regions.md) lets an action
with `target_region` require `recheck_region: true`. Before using any focused
control window, require exactly one complete region matching the reviewed
kind and normalized text. Its reference must equal the current
`focus.region_ref`. The browser binds these by node identity when the root
is retained. An omitted root, a matching descendant alone or any failed
recheck stops as `unverified` before continuation or approval. The strict
boolean defaults to false. Only true changes the recipe digest. The check
adds no reads and covers discovery through the action proposal.

The shipped catalog includes the reviewed X home-feed briefing below; private
account definitions remain deployment-owned. Engineering-owned definitions
require site-specific fixtures and review before activation. Users do not author
or maintain these technical definitions. Unknown sites retain protected-page
differential sign-in verification and the ordinary agent execution path.

All hosted browsers remain headed (ADR-0145). A trusted ceremony or differential
verification explicitly permits login-page reads; headed agent leases still
check authentication interruptions. Remote verification reserves two additional
browsers within the existing service-wide cap of three, until both loads close,
including after cancellation. Frame and input requests wait for the ceremony
operation lock without holding the service admission lock, then revalidate the
capability before accessing the page.


### Reviewed X feed briefing (ADR-0176)

The default-off `BROWSER_FEED_WORKFLOW_ENABLED` switch admits the `x-home-briefing`
recipe. It matches complete normalized owner intent, either an
explicit phrase or a SHA-256 digest of the reviewed long schedule instruction.
No private prompt or identity is in the catalog. Ambiguous, changed or untrusted
requests use ordinary execution; the newest complete owner message controls
selection. A READY selected X profile and a pinned observation tool supporting
article extraction are required. Account identity remains the isolated service's
private ADR-0175 verification responsibility, not a feed-text inference.

`browser.observe@1.8.0` adds `extract.kind: articles`, retaining 1.7.0 for pinned
runs. Index selects a visible main region; columns 0 and 1 are a bounded visible
article excerpt and its unique visible timestamp link. Only articles intersecting
the viewport qualify, with scope `main_document_viewport_articles`. The article
box must retain positive area after intersection with the window and the
applicable overflow clips, including scroll panes above the selected main
region. Viewport overflow applies once. Positioned boxes can escape intermediate
clips, and an overflow clip margin can extend a visible edge. Reflections
on the pane or its ancestors reverse the corresponding border insets. A
wrapper that generates no transformable box contributes no transform.
Inline SVG groups can transform HTML inside a `foreignObject`.
Nesting still follows all composed ancestors. Fully clipped and nested articles consume no row slot.
Partly visible articles remain eligible. This geometric check cannot establish
whether another element covers the article.

Discovery retains the 8,192-source-node and 4,096-row-node ceilings. Checking
the clipping ancestors spends the row budget. If the walk runs out of visits,
omit the unchecked article and set `row_scan_limit_reached`. Per-article text and
link walks each inspect at most 256 nodes. Excerpts retain 256 characters and
explicit truncation; incomplete or ambiguous link walks supply no link. Hidden,
editable, nested-article and frame content is excluded. The excerpt also
omits the contents of `time` elements inside article anchors, even when
the anchor loses its `href`. The separate timestamp-link scan still returns
eligible URLs. Dates in prose outside anchors remain part of the excerpt.
Links must use public HTTPS on the document origin and contain no credentials,
query or fragment. They are
resolved against the anchor's document base before checking the origin and
comparing destinations. Visible timestamp links must agree on one eligible
URL. A blank or rejected destination, including an empty query or fragment,
leaves the excerpt unlinked. Links supply no navigation or action authority
and do not verify dates. Existing revision, row, byte, output-admission,
trust and atomic-cleanup contracts apply.

The finite `collect_feed` step is restricted to an X home navigation followed by
collection; it cannot mix other actions into that recipe. It seeks six distinct
linked excerpts from at most four windows of three articles, accepting explicitly
partial excerpts but never missing/invalid links. Exact home location and X post
URL structure are mandatory. The extracted URL text and string value must
agree exactly, without trimming or removing URL components. Post IDs
deduplicate evidence. Up to six empty or stale-read retries wait one second
and recheck bounds before dispatch. A home
navigation that only timed out is repeated at most twice, likewise bounded: the
first call also acquires and verifies the signed-in browser, which can leave the
page load too little of its allowance. A repeat joins the browser the call
before it was starting (ADR-0387). Exhausted startup recovery stays final.
The empty home shell cannot complete collection. Only an extraction with no
usable excerpts can spend an empty-window retry. A window of timestamp links
alone uses this retry while post bodies load. Changing the age label on an
unlinked article cannot make the same excerpt new. A linked post counts as
progress only when its post ID is new, even if its timestamp or text changes.
An unlinked article (an ad, or an incomplete or ambiguous link walk) can
justify scrolling past it when its excerpt has not appeared before. Retain
the bounded excerpt digests for both kinds of rows so a lost link alone
cannot make a post new. A nonempty window with neither kind of progress
stops immediately as `insufficient_evidence`. Only this stop tells the
briefing that the visible feed repeated. A previously unlinked excerpt can
still supply evidence when a qualifying new post ID appears.
At most three bounded scrolls use one unique fresh
Account menu control as an anchor, through normal policy and effect accounting.
A lost scroll response permits one final observation and, on the exact home
page, at most one article extraction against that revision. Neither generic
recovery nor feed retries may add reads to this pass. Even if the read fails,
the page changes or the sample reaches six posts, stop as `uncertain_scroll`
without another scroll. Authentication uses verified same-run resumption.
Generation changes clear captured post IDs, restart home navigation and exclude
earlier evidence, while retaining the retry/scroll ceilings and possible-effect
state. Calls, steps, cancellation and deadlines remain inside the ordinary run
budget and the recipe's 180-second ceiling. That ceiling bounds the workflow's
own activity: time the run spends suspended for sign-in does not count against
it, while the run deadline still does.

Final synthesis has no tools. It uses only qualifying rows from current-generation
extraction calls. Before context budgeting, the runtime makes a temporary copy
of each browser result for the briefing. Only the selected extraction calls
contribute rows. Each post ID contributes its first qualifying excerpt, explicit
truncation flag and same-row URL. Other browser results carry an empty list.
This keeps call/result pairs, event references and external-untrusted labels
while excluding page text, duplicate rows and old-account observations. The
checkpoint and event log retain the original results. The reporting control
lists and counts only qualifying posts in results that reached the request
intact. If revalidation of an older checkpoint or replacement of a result
with a budget pointer leaves fewer than six, a verified collection reports
`insufficient_evidence`. Other stop reasons still stand. Reporting never
restarts collection or replays a scroll. The briefing cites
observed links and describes an observed-feed sample. Six posts verify collection
but do not establish a trend. Summarize two or three recurring topics only when
the evidence supports them. Acknowledge fewer topics or omitted evidence without
substituting public trends. The synthetic fixture suite covers the recipe.
Production activation requires the qualified private account catalog,
the matching browser/application release and a successful live scheduled briefing.

## Owner continuation and specific Follow consent (ADR-0172)

Website Access is available in an existing chat. Authenticated owner admission
can bind an owned profile, with serialization against starting another run.
Changing the selected account during active work is rejected. New runs refresh
their context for changed bindings even when permission scopes are unchanged.

A complete affirmative request to follow one X handle records a server-resolved
target on its owner message. Pronouns resolve only to one unique X profile URL
in the latest assistant answer; quotes, negations, ambiguous or compound requests
do not grant this specific consent. A direct “Approve” or “Approved” reply to a
scheduled Friday follow recommendation also identifies the target when the
linked name and handle match the single approve-or-deny Follow question and
there is one unique X profile. The latest user event must still be the scheduler
seed for that answer. The owner reply supplies consent for one click.
One matching owned account may be reused;
multiple matches require selection. Missing access creates a durable preflight
question. Connecting a READY X profile resolves that question and resumes the
same run with fresh capability pins, without inventing another user message.
An already bound account uses the existing verified authentication continuation.

The consent authorizer requires a top-level owner run, the unchanged latest owner
message, current profile access and a request no older than thirty minutes. It
consumes an event receipt before dispatch. Its isolated-runtime constraint permits
only a click on the exact profile's button whose complete labels identify Follow
for that handle. Following, Unfollow, other accounts, and unrelated controls are
not covered. Success requires positive Following evidence on the same profile;
missing evidence reports an uncertain, non-retryable outcome. This initial
contract is deliberately specific to X Follow; other writes use their existing
approval paths. An already-followed account is reported without clicking.

Under [ADR-0363](../adr/0363-owner-approval-boundaries.md), ordinary research
controls on the selected origin remain eligible after an owner chat checks the
clock or updates working notes. The same live checks apply at dispatch.
