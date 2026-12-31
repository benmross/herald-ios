---
name: ios-apps
description: Build, test, sign, and publish native iOS apps for the user, from an idea to an App Store submission, by driving their Mac over SSH from Herald's machine. Use this whenever they want an iPhone app built, changed, tested on a simulator or device, archived, uploaded to TestFlight, or submitted for review. Covers the project shape that does not silently break, how to test and screenshot without touching the device, the signing and provisioning path that works headlessly and the one step that does not, App Store Connect's real requirements, and the traps that each cost a full build cycle the first time.
---

# Building and shipping iOS apps

All of this was learned by shipping Emulsion, a wallpaper app, to the App Store on
8 September 2026, in one afternoon. Everything stated here was verified.
Read `references/publishing.md` before a submission and
`references/testing.md` before trying to prove an app works.

## The machine

Herald's machine may have no Xcode. Every build, simulator and signing
operation happens on a Mac over SSH (Tailscale works well). This install's
specifics are settings and a ledger note, never this file:

```bash
herald config get ios        # build_host, fallback_host, team_id, signing_identity,
                             # ota_url, ota_dir, bundle_prefix, node_bin
herald context ios-build-setup   # machine facts: keychains, devices, quirks
```

Below, `$MAC` means `ios.build_host`. A laptop with its lid closed drops off
the network and `ssh` times out. That is ordinary, not a fault. Retry two or
three times with a sleep before concluding anything is wrong.

- The App Store Connect API key's identifiers are in secrets.json under
  `appstore` (`issuer_id`, `key_id`, `key_path`). A session never needs to read
  them: `lib/ios_asc/client.py` loads them for API calls, and `ios.testflight`
  reads them inside Herald when it uploads. Never print them, and never pass
  them to xcodebuild or altool by hand; Herald's guard blocks that and it costs the
  user a second tap.
- `scripts/asc.py` in this skill is a working authenticated client. Import it
  and call `get("apps")`. It signs its own ES256 JWT.
- If Node is not on PATH, `ios.node_bin` says where it is. Export it before
  running any web build.

## Preflight, before writing any code

Run this first. Two of these have each cost a full build-and-upload cycle.

```bash
scripts/ios-doctor     # Mac, Xcode (beta?), keychain, certificates and their expiry,
                       # profiles, API key, disk, simulators, install-page server
```

- **A beta Xcode cannot ship.** App Store Connect rejects the build at the very
  last gate, after signing, uploading and all the metadata work are done. If
  `xcode-select -p` points at `Xcode-beta.app`, or `xcodebuild -version` shows a
  beta, stop and have the user install release Xcode from the Mac App Store, then
  `sudo xcode-select -s /Applications/Xcode.app`. Both can coexist.
- Check the deployment target against reality, not against the version number.
  iOS 26 sounds new and was a year old by September 2026, at 79% of all iPhones
  (Apple's own figure). Look it up at developer.apple.com/support/app-store/
  rather than guessing from how large the number is.

## Project shape

**Check a hand-written `.xcodeproj` into git. Do not use XcodeGen.**

XcodeGen rewrites whatever sits at `info.path` and `entitlements.path` back to
a bare template on *every* `xcodegen generate`. On HeraldHealth this silently
deleted `NSHealthShareUsageDescription` and both HealthKit entitlements, twice,
and each one only surfaced as a crash on a real device because Info.plist keys
have no build-time check at all. A clean `CODE_SIGNING_ALLOWED=NO` build is not
evidence those files are intact.

If a project must use XcodeGen, put the contents in `project.yml` under
`info.properties` and `entitlements.properties` so the generator owns them, and
delete the hand-maintained files so nothing can diverge.

Otherwise:

- `TARGETED_DEVICE_FAMILY = 1` for iPhone only.
- Capabilities come from entitlements. An app with no entitlements file needs
  no App ID capabilities at all. Saving to Photos is add-only and is just
  `NSPhotoLibraryAddUsageDescription` in Info.plist, not a capability.
- Commit at every milestone. A long build is exactly when an interruption
  happens, and `git log` is the cheapest handoff to the next session. The
  session that wrote Emulsion wrote the entire app and committed nothing.

## Dialogs on iOS 26

**Attach `.confirmationDialog` to the button that opens it, never to a screen or
container.** Since iOS 26 an action sheet on iPhone is a popover pointing at the view
the modifier hangs off. Attached to a whole screen, it points at that screen's frame and
lands somewhere arbitrary: over a Start button, mid-list. It looked right on earlier
iOS (a bottom sheet ignores its anchor), which is why code written before iOS 26 and
simulator checks of a different screen miss it. `.alert` is centred and
unaffected. As a popover the cancel button isn't shown; a tap outside cancels. Before
shipping: `grep -rn confirmationDialog` and check each sits on its button.

## The loop

```bash
rsync -az --delete --exclude '.git' ./ $MAC:Developer/<Name>/
ssh $MAC 'cd ~/Developer/<Name> && xcodebuild -project <Name>.xcodeproj \
  -scheme <Name> -sdk iphonesimulator \
  -destination "platform=iOS Simulator,name=iPhone 17 Pro" \
  -derivedDataPath /tmp/dd CODE_SIGNING_ALLOWED=NO build'
```

**Batch remote work into one script.** Build, install, launch, screenshot and
fetch in a single `ssh` invocation that returns one artefact. Fifteen separate
round trips cost far more wall clock than the work inside them, and a lid
closing mid-sequence loses the whole sequence.

The `--exclude '.git'` above has a cost: the Mac copy is not a repository, so
Xcode reports no source control and Xcode Cloud refuses to configure. If the user
wants either, clone from GitHub on the Mac and `git pull` instead of rsyncing.

## Judgment that generalises

- **Measure before optimising, and delete before fixing a third time.**
  Emulsion shipped with an adaptive-resolution renderer that caused three
  separate visible bugs. It was fixed three times before anyone asked what it
  bought: measured, 0.06 to 0.75 ms a frame against an 8.3 ms budget. It was
  removed, 194 lines for 35. Three bugs in one component is a reason to question
  the component.
- **A container's shape change needs its contents rechecked.** Two of that
  day's UI bugs were caused by the previous fix in the same area.
- A debug build can send its own logs: POST them to `herald devlog url <app>` and read
  them with `herald devlog show <app>`, instead of asking the user to paste them.
- Screenshots and simulators cannot see a real device. Say plainly what has
  only been verified in a simulator.

## Signing (rewritten 9 December 2026)

**Never rely on `-allowProvisioningUpdates` with the API key.** It signs only while
Xcode has nothing to create on the developer site. An App Group or iCloud
container is such a thing: an archive failed with "Authentication
failed: bearer token", then fell back to the wildcard team profile, which carries
neither App Groups nor Associated Domains. `scripts/ios-sign <project> <scheme>
[appstore|development]` (lib/ios_asc/signing.py) does Xcode's job through the API:
it finds the app and every extension (bundle ids prefixed by the app's), registers
missing App IDs, turns on the capabilities their entitlements need, keeps one
profile per App ID and kind (`Herald appstore <id>`, `Herald development <id>`),
remakes it only when it stops covering the target (capability, group, certificate,
expiry, new device), installs it on the Mac and prints an xcconfig and export
options for manual signing. `ios-run` and `ios.testflight` use it.

The one human step left: **an App Group or iCloud container must be created on
developer.apple.com and ticked on each App ID that uses it** (no API can). `ios-sign`
stops with the exact steps; after the user does them, run it again. New entitlements
otherwise need nothing from the user.

## Publishing

See `references/publishing.md`. Everything is automatable except creating the
app record (`apps` allows GET and UPDATE, not CREATE) and the App Group step above.

**TestFlight: build first, then at most one tap (rewritten 30 December 2026):**

```bash
scripts/ios-testflight <repo> --project ios/App.xcodeproj --scheme App --attach \
  [--set SETTING=value] [--exclude path] [--forbid DEBUG_MARKER] [--check-url URL] [--show]
```

Run it with `run_in_background`, and never write a script of your own around it. In order:

1. It syncs by checksum and compares the Mac's copy with the commit, file by file, before and
   after the archive. It signs, exports, and checks bundle id, version and build on the app and
   every extension, the Apple Distribution signer, export compliance and the forbidden markers.
   `--check-url` also wants that address in the built Info.plist, and an answer from it.
2. The build is kept: the payload and a record of what was built from which commit are in
   `~/.herald/run/ios-testflight/`. If anything stops later, `--prepared <payload.json>` goes on
   from there. Building the same app again replaces the kept IPA on the Mac.
3. It uploads at once when the app's no-tap entry allows it. Otherwise it says why not, asks
   for one tap with the same reason in it (open for 12 hours), prints the commands for after the
   tap, and ends. The checkout may move on meanwhile. Never ask twice or rebuild while it is open.
4. `--attach` queues `scripts/ios-attach`, a job on Herald's machine that waits for Apple, puts
   the build on the App Store version of the same number and wakes you. It never submits.

**Uploads without a tap** are the user's decision, per app, in `ios.testflight_no_tap`; never
add or loosen an entry without being asked. They reach internal testers only and are logged as amber.
What an entry holds and every condition: `lib/ios_asc/notap.py`. If a check fails, fix its cause or
take the tap; never change the gate to get past it. App Review, external testers and releases
always take a tap. Logs: `~/.herald/logs/ios-testflight/`.

To let people install it, `scripts/ios-beta internal`, then `external` (Beta App Review and the
public link), each one tap; see `references/publishing.md`, TestFlight.

## New app, start to finish (verified 7 November 2026)

1. `scripts/ios-new <Name> [bundle-id]` stamps a buildable iPhone-only SwiftUI project into
   `projects/<name>-ios` in the Herald checkout from `template/` (hand-written project,
   git-initialised, team from `ios.team_id`, bundle id from `ios.bundle_prefix` unless given).
   Load `herald-projects` first: new repos are private, commit at milestones.
2. Write the app. Info.plist keys go in the project's build settings (`INFOPLIST_KEY_*`)
   or an Info.plist file added to the target; entitlements only if a capability needs one.
3. `scripts/ios-run <project-dir> <Name>` builds on `ios.build_host` (falling back to
   `ios.fallback_host` if it is unreachable) and prints a one-tap install link and the
   install page. Hand it over as described under "Giving the user the build" below.
4. The user taps Install. A re-run with the same bundle id updates in place.
5. Simulators work headlessly over SSH: `xcrun simctl boot` and `xcrun simctl io <device>
   screenshot`.

Publishing: `scripts/ios-asc` (status, draft, submit) and `references/publishing.md`.

Known limits: development builds only run on phones registered in the account and expire with
the profile (about a year). The build Mac needs to be reachable and logged in, for the keychain
below.

## Fast install to the phone (verified 7 November 2026)

`scripts/ios-run <project-dir> [scheme]` rsyncs the project to the build Mac
(`IOS_BUILD_HOST` overrides `ios.build_host`), signs it for development through
`ios-sign` (so App Groups work too), unlocks the build keychain, archives, exports
a development IPA, pulls it to `ios.ota_dir` (default `~/ota`) and prints the
install page at `ios.ota_url`. The scheme defaults to the folder name; pass it when
they differ (chess-ios builds scheme Chess). A small app builds and publishes in seconds. The scheme
must equal the project name unless given. Serving over the tailnet works even on
networks that isolate clients and block `devicectl`.

### Giving the user the build (13 December 2026)

`ios-run` prints three lines: the build time, an `itms-services://` install link,
and the install page URL. In the Herald app, send the install link as a Markdown
link, for example `[Install Lightwell](itms-services://?action=download-manifest&url=...)`:
one tap shows the iOS install prompt, with no Safari page. Every published build is
also under Settings > Developer builds in the Herald app (`GET /v1/builds`), so say
so instead of pasting the page link. Send the install page URL only on a surface that
cannot open `itms-services` links (Telegram). iOS installs straight from the server
and keeps no copy of the package on the phone; `ios.ota_dir` holds one IPA per app,
overwritten by each build.

- Serve `ios.ota_dir` over HTTPS at `ios.ota_url`: iOS refuses plain-HTTP
  manifests. A local static server plus `tailscale serve --https=<port>` keeps it
  on the tailnet only.
- The build Mac needs `~/.config/build-keychain-pw` and `build.keychain-db`, made
  once from a GUI Terminal, because codesign cannot reach the login keychain over
  SSH (errSecInternalComponent). Keep only Apple identities in it.
- With the phone on USB, `xcrun devicectl device install app --device <udid> <app>` installs in ~3s.
- A new bundle id is registered and provisioned on first build. Development IPAs only install on
  phones registered in the account: `scripts/ios-device add <udid> "<name>"` registers one, and
  the next build's profile includes it.
- Never `pkill -f` a pattern that appears in your own command line: it kills the shell.
