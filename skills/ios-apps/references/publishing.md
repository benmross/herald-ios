# Getting an app onto the App Store

Verified end to end on 8 September 2026 with Emulsion, from an
empty account to "Waiting for Review" in about ninety minutes, most of which
was spent on things listed here as traps.

Use `scripts/asc.py` for anything read-only. It authenticates and returns JSON:

```python
import sys; sys.path.insert(0, "<skill>/scripts")
from asc import get
get("apps"); get("builds", "?limit=5&sort=-uploadedDate")
get("certificates"); get("profiles"); get("bundleIds")
```

**Listing drafts and submission have tools now (7 November 2026).**

- `scripts/ios-asc status <bundle-id>` shows what the editable version's listing holds and
  what still blocks submission. Read only. Verified against Emulsion's real listing.
- `scripts/ios-asc draft <listing.json>` writes the draft: store text, app name and subtitle,
  privacy URL, the attached build, screenshots and App Review contact details. The JSON
  shape is in `lib/ios_asc/draft.py`; give only the blocks to change (just `review` for new
  review notes). It is checked for Apple's length limits, review notes included, and for em
  dashes first. Drafts only change the user's own App Store Connect page. **The write paths are
  unit tested but have not yet run against Apple's API**, so the first real use should be
  watched, and a failure should be reported with the API's message.
- `scripts/ios-asc submit <bundle-id>` files `ios.submit-review`, a red action: it refuses
  unless the listing is complete, then shows the user exactly what Apple would receive and waits
  for their tap. Nothing else in the extension can write to `reviewSubmissions`
  (`client.write` checks `red.acting()`). Use `--show` to see the tap text without asking.
- `herald act run ios.withdraw-review --payload-file <payload.json>` withdraws one
  submission after its own tap. The payload binds `app_id`, `version_id`,
  `submission_id` and the currently attached `build_id`. It refuses anything
  beyond one app-version item or anything no longer Waiting for Review.
  Upload and verify the replacement first; after withdrawal, attach it with
  `ios-asc draft`, verify readiness, then use the usual `ios-asc submit` tap.
- `scripts/ios-review-watch <bundle-id> <version> --queue` watches a submitted version and wakes
  you when Apple's answer is in.
- Creating the app record is still web UI only.

## Order of operations

1. **Preflight the toolchain.** See SKILL.md. A beta Xcode wastes everything
   downstream.
2. **Register the bundle ID.** Developer portal or `POST /v1/bundleIds`.
3. **Distribution certificate.** The user creates it in Xcode
   (Settings > Accounts > Manage Certificates > Apple Distribution). Check with
   `get("certificates")` that a `DISTRIBUTION` row exists; two `DEVELOPMENT`
   rows are not enough.
4. **Create the app record.** Web UI only. Confirmed: `POST /v1/apps` returns
   "The resource 'apps' does not allow 'CREATE'. Allowed operations are:
   GET_COLLECTION, GET_INSTANCE, UPDATE".
   - **Name must be globally unique.** Not checked until Create is pressed.
     A collision does *not* mean renaming the app: `CFBundleDisplayName` (the
     home screen) and the bundle ID are separate strings and only the store
     title has to be unique. "Emulsion" was taken; the app is still Emulsion on
     the phone and "Emulsion: Grain Wallpaper" in the store.
   - **SKU is permanent.** Use the bundle ID so everything is keyed alike.
5. **Archive and upload.** `scripts/ios-testflight` (one tap, or none for internal testers when
   the user has set that up). See SKILL.md, Publishing, and Signing below.
6. **Metadata and screenshots.** See the fields section.
7. **Submit.** Always the user's, every time, no exception.

## Signing

Fully headless since 9 December 2026; see SKILL.md, Signing. In short:
`scripts/ios-sign` keeps App IDs, capabilities and per-target profiles current
through the API and writes manual-signing settings; the build keychain on the Mac
(`~/.config/build-keychain-pw`, unlocked in the same SSH session as the export,
or codesign fails with errSecInternalComponent) holds the Apple Distribution and
Development identities; `scripts/ios-testflight` archives, exports, checks and
uploads. Xcode's GUI is not needed for any of it.

History worth keeping: `-allowProvisioningUpdates` with the API key did work for apps
without App Groups (Emulsion among them), which is why it was the
documented path; it fails as soon as a target needs an identifier only the portal
can create.

Bump the build number before any re-upload; build numbers cannot repeat within a
version (`ios-testflight` picks one above the highest by default). Builds take a few
minutes to appear; `scripts/ios-attach <bundle-id> <version> <build> --queue` waits for
`processingState=VALID` and attaches the build to the version (`ios-testflight --attach` does it for you).
**Export compliance:** the app's Info.plist needs `ITSAppUsesNonExemptEncryption`
(`INFOPLIST_KEY_ITSAppUsesNonExemptEncryption = NO` for apps using only the OS's
encryption), or TestFlight holds the build at Missing Compliance; `ios.testflight`
refuses to upload without it.

## Screenshots

Render them natively. Never resize, especially for anything with fine detail:
resampling grain is exactly the operation that causes aliasing, and on a
generative-texture app the texture is the product.

App Store Connect has separate slots per display class and rejects anything
that does not match the slot exactly:

- **6.9 inch**: 1320 x 2868. iPhone 17 Pro Max simulator.
- **6.5 inch**: 1284 x 2778 or 1242 x 2688. iPhone 13 Pro Max simulator.

`xcrun simctl list devicetypes` still carries retired device types long after
the hardware is gone, so any legacy size can be rendered natively:

```bash
xcrun simctl create shot65 \
  com.apple.CoreSimulator.SimDeviceType.iPhone-13-Pro-Max \
  com.apple.CoreSimulator.SimRuntime.iOS-27-0
```

Always set a clean status bar first, or the shots carry whatever the simulator
felt like showing:

```bash
xcrun simctl status_bar $D override --time "9:41" --cellularMode active \
  --cellularBars 4 --wifiBars 3 --batteryState charged --batteryLevel 100
```

Vary the content between frames. The first Emulsion set showed the same plate
five times, which badly undersold an app whose premise is fourteen looks. A
DEBUG launch-argument that picks the starting state makes this trivial.

## The fields

Write each into its own file, measured against Apple's limit, so pasting is
mechanical. Limits: name 2 to 30, subtitle 30, promotional text 170, description and what's
new 4000 characters; keywords 100 and review notes 4000 bytes, so accents count double.

- **No hard line wraps in prose fields.** App Store Connect wraps text itself.
  Writing the copy at 76 columns in Markdown and pasting it bakes mid-sentence
  breaks into the listing at a width matching no device. Keep paragraph breaks
  and all-caps section headings; unwrap everything else.
- **Follow the user's writing preferences** (`ledger/identity/preferences.md`).
  If they rule out em dashes, rewrite rather than substitute; a blind swap to commas
  produces comma splices, which is a worse tell than the dash.
- **Privacy policy URL is required** and must be a real page. For a
  no-network app, host one on the project's own site.
- **Export compliance**: no encryption beyond the OS means answer No.
- **App Privacy**: "Data Not Collected" if nothing leaves the device. Photos
  add-only is a write, not a read, and still counts as collecting nothing.

Fields that look required and are not: **Routing App Coverage File** (only for
apps declaring `MKDirectionsApplicationSupportedModes`), App Review demo
account when there is no login, and release notes on a 1.0.

## TestFlight

Runs in parallel with App Store review and does not delay it.

- **Internal**: instant, no review, but testers must be users on the user's App Store
  Connect account. That means giving friends access to their developer account.
  Rarely worth it for anyone but the user, though Apple wants an internal group before
  an external one.
- **External**: up to 10,000, join by tapping a public link with no account,
  but needs a Beta App Review. Separate from App Store review and usually much
  faster, though not instant, so it does not help if the app is minutes from
  approval anyway.

`scripts/ios-beta` does both, each after one tap (`ios.beta`, `lib/ios_asc/beta.py`):

1. `ios-beta status <bundle-id>`: processing, review state, groups and the public link. Read only.
2. `ios-beta internal <bundle-id>`: a group that gets every build, with only the account holder
   in it (`--tester EMAIL` names other App Store Connect users instead).
3. `ios-beta external <payload.json>`: the beta description, feedback email, privacy URL, review
   contact and notes, encryption answer, group, build, submission and public link. The tap
   shows every field. The JSON is described in `beta.py`; keep it out of the repository, since it
   holds a phone number (`*.local.json` is ignored here).

Both can be run again: what is already there is left alone. If Apple refuses the public link
before approval, run `external` again with the same file once `status` says approved. `--show`
prints the tap text without asking. **The writes are unit tested against Apple's published
API specification but have not yet run against Apple**, so watch the first real use.
`BETA_CONTRACT_MISSING` from Apple is about the account's agreements, not the payload.

Never distribute a build made with beta Xcode, even to testers.
