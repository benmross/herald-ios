# herald-ios

A [Herald](https://github.com/benmross/herald) extension for building native
iOS apps from a machine that has no Xcode. Herald drives a Mac over SSH: it
scaffolds projects, builds them, publishes a tap-to-install page for your phone,
and fills in App Store listings. Submitting for review always waits for your tap.

```bash
herald ext install https://github.com/benmross/herald-ios
herald ext setup ios
```

## What you need

- A Mac with release Xcode (a beta Xcode cannot ship to the App Store), reachable
  over SSH with key auth. Tailscale works well.
- An Apple developer account and its Team ID.
- An App Store Connect API key. Its identifiers go in Herald's secret store under
  `appstore` (`key_id`, `issuer_id`, `key_path`), and a copy of the `.p8` goes at
  `~/private_keys/AuthKey_<key_id>.p8` on the Mac for xcodebuild.
- A build keychain on the Mac. `codesign` cannot reach the login keychain from an
  SSH session (`errSecInternalComponent`), so create a dedicated keychain once from
  a GUI Terminal, import your Apple signing identities into it, and save its
  password to `~/.config/build-keychain-pw`. Keep only Apple identities in it.
- An HTTPS address serving `ios.ota_dir` (iOS refuses plain-HTTP install
  manifests). `tailscale serve --https=<port>` in front of a local static server
  keeps it private to your tailnet.

## What it provides

- The `ios-apps` skill: how Herald sessions build, test and ship, and the traps
  that each cost a full build cycle the first time.
- `ios-new <Name> [bundle-id]`: a buildable iPhone-only SwiftUI project.
- `ios-run <project-dir> [scheme]`: build, sign and publish an install link.
- `ios-testflight <repo> --project ... --scheme ...`: builds the checkout's commit, signs it,
  checks it (that the Mac compiled exactly this commit, version, signer, export compliance, debug
  markers) and keeps the result. Then it asks for one tap and uploads those bytes to TestFlight.
  An interrupted upload goes on without a new build.
- `ios-attach <bundle-id> <version> <build>`: waits until Apple has processed a build and puts it
  on the App Store version of the same number. `ios-testflight --attach` queues it.
- `ios-review-watch <bundle-id> <version>`: says when Apple's review state changes.
- `ios-beta status|internal|external`: what lies between an uploaded build and people
  installing it. `internal` makes a group that gets every build, with the account holder in
  it. `external` sets the beta description, review contact and group, submits the build to
  Beta App Review and turns on the public link, after one tap that shows every field.
- `herald act run ios.notarize --payload-file FILE` has a signed Mac app notarized by its own release
  script, after a tap naming the app's code hash and the script's (`lib/ios_asc/notarize.py`).
- `ios-sign <project> <scheme> [appstore|development]`: App IDs, capabilities and
  provisioning profiles kept current through the App Store Connect API, for apps
  Xcode's own provisioning can't sign (App Groups, iCloud containers).
- `ios-doctor`: checks the Mac, Xcode, keychain, certificates, profiles, disk and
  devices before you need them.
- `ios-device list|add <udid> <name>`: register a test iPhone.
- `ios-asc status|draft|submit`: App Store Connect listing status and drafts.
  `submit` is a red action: it shows exactly what Apple would receive and waits
  for your tap.

## Uploads without a tap

By default every upload waits for a tap. For an app whose internal testers are your own, you
can let uploads through when your test gate passed:

```bash
herald config set ios.testflight_no_tap '{"com.example.app": {
  "gate": "tools/gate.sh --check", "origin": "https://github.com/example/app.git"}}'
```

`gate` runs in the checkout and must exit 0 only when exactly that code passed your tests.
`origin` is the repository the app is built from. An upload then goes out alone only if, at that
moment, the checkout is clean and at the commit that was built, that commit is on a branch of
`origin`, the gate passes, the signed app passes every check, and no external group could get the
build. If one of these fails you are asked for a tap, and told which. Optional: `settings`, the
build settings an upload may set with `--set`, and `forbid`, text the app must never contain.
These uploads are in Herald's actions log. App Review, external testers and releases always need a tap.

The gate is only as good as who can change it: keep it in the repository, where a change to it shows.

Settings are listed in `herald-extension.json` and asked by `herald ext setup ios`.
