# 🧢 Cappy: An iOS Screenshot Workflow

Capture repeatable App Store screenshots from an iOS app running in the Xcode
Simulator. Define the devices, screens, and interactions in a JSON recipe, then
run the same recipe when the app changes. Use the resulting PNGs directly or
sync them to editable AppScreens projects for design, export, and delivery to
App Store Connect.

| File | Purpose |
| --- | --- |
| [capture-screenshots.py](capture-screenshots.py) | Builds the app and UI tests, runs the recipe on the selected simulators, and exports PNGs and accessibility trees. |
| [ScreenshotTests.swift](ScreenshotTests/ScreenshotTests.swift) | Launches the app and executes the recipe’s UI actions using XCTest. |
| [recipe.json](recipe.json) | Starter configuration for the Xcode project, scheme, app bundle ID, devices, and shots. |
| [sync-appscreens.py](sync-appscreens.py) | Maps captured PNGs to saved AppScreens placements, previews changes, and applies them when requested. |

## 1. Install in your app repository

From your app repository root, copy this directory into the repository.
Replace the example path with the location of your `screenshot-workflow` directory.

```sh
cp -R "/path/to/screenshot-workflow" .
```

Capture requires macOS, Python 3.9 or later, and Xcode with the simulator runtimes
in your recipe. AppScreens and App Store Connect setup are optional for local capture.
The scripts use `DEVELOPER_DIR` if set and default to
`/Applications/Xcode.app/Contents/Developer`. Ignore `build/` in Git.
Run the commands below from the app repository root. Commit the workflow directory
and shared scheme so another checkout can run the same recipe.

In Xcode, add an **iOS UI Testing Bundle** targeting your app. Add the existing
`screenshot-workflow/ScreenshotTests/ScreenshotTests.swift` by reference to
that target. Leave the file inside the workflow directory. Create or duplicate
a scheme named **ScreenshotCapture**, share it, and set its Test action to **Debug** with the
screenshot UI test bundle as its only test target. Confirm the app and UI test
bundle build for that action. One test plan or a scheme without a test plan works.

Edit `screenshot-workflow/recipe.json`. Set `project` to the path to your
`.xcodeproj` or `.xcworkspace`, relative to the recipe file. Set `scheme` and the simulator app’s
`bundleIdentifier` to match Xcode. Use `xcrun simctl list` to find available
device types and runtimes. Choose sizes and locales to cover the new app’s
listing and supported devices. [Apple screenshot specifications](https://developer.apple.com/help/app-store-connect/reference/app-information/screenshot-specifications)

## 2. Define and capture your screens

Give every shot a unique ordered name, such as `01-home`, and a `steps`
array. Each shot starts with a fresh app launch. Build up the screen using
`wait`, `tap`, `type`, `assertValue`, `scrollTo`, `swipe` or `pause`.
Use stable accessibility identifiers as targets. Exact accessibility labels also
work. Steps can specify a `kind` of `button`, `text`, `textField`,
`textView` or `scrollView`. Swipe and scroll steps take `direction` and
`count`. Wait and pause steps take `seconds`. Type and assert steps take `text`.
The accompanying `-ui.txt` files show the accessibility tree.

The app can use its ordinary launch flow. For stable demo data or shortcuts,
add a Debug simulator hook in your app. If present in the recipe, the runner
passes the fixture directory as `SCREENSHOT_FIXTURE`, the shot’s `screen`
as `SCREENSHOT_SCREEN`, and its string-valued `inputs` object as JSON in
`SCREENSHOT_INPUTS`. Choose a different prefix with `appEnvironmentPrefix`.
The fixture path is relative to the recipe. A top-level `launchArguments`
array adds app-specific arguments to the standard language, locale and text-size
settings. Use fictional data and reset or isolate mutable demo state in the
hook if persistence would affect later shots.

```sh
python3 screenshot-workflow/capture-screenshots.py --validate
python3 screenshot-workflow/capture-screenshots.py --device iphone-medium --shot 01-home
python3 screenshot-workflow/capture-screenshots.py
```

Find native opaque PNGs in `build/screenshots/<run>/<device>/<shot>.png`.
Keep the run’s top-level `recipe.json` with the PNGs so sync can check their
expected dimensions. Set `size` to the native portrait dimensions. The
runner swaps width and height for landscape, which can be set per device or
shot. For an explicit simulator panel, such as iPhone Duo, use
`display: "primary"` or `"primary-1"` and follow the Device Hub prompt
when a device specifies `pose: "closed"` or `"open"`.

## 3. Sync captures to AppScreens (optional)

1. In AppScreens, create a project for your app or copy a design you have
   permission to reuse. Set the project’s output sizes and languages. Import
   the first run’s PNGs into editable Device layers and save the project.
   Assign an explicit source image for each size and language you want to
   refresh independently. Inherited sources follow their original assignment.
2. Create a **Projects only** key in AppScreens **Account → API Access**.
   Supply it to the terminal or CI through `APPSCREENS_API_KEY`.
   [AppScreens connection instructions](https://appscreens.com/developers/connect)
3. Generate the local mapping from the saved projects. Use the project IDs from
   their editor links. Repeat `--init-mapping` for each project.

   ```sh
   python3 screenshot-workflow/sync-appscreens.py --init-mapping iphone=YOUR_PROJECT_ID
   ```

4. Edit `screenshot-workflow/appscreens.json`. Set every entry’s `path` to a
   run-relative PNG such as `iphone-medium/01-home.png`. Use the entry’s
   `label`, `targetId`, `language`, and `field` to identify which
   placement it represents. Several placements may reference the same file.
   The AppScreens IDs in the manifest identify the saved slots. Keep them intact.
5. Pass an actual run directory to the sync script. The first command previews
   the assignment changes. The second applies them.

   ```sh
   CAPTURE_RUN="build/screenshots/your-run-timestamp"
   python3 screenshot-workflow/sync-appscreens.py "$CAPTURE_RUN"
   python3 screenshot-workflow/sync-appscreens.py "$CAPTURE_RUN" --apply
   ```

For later refreshes, `python3 screenshot-workflow/capture-screenshots.py --sync-appscreens`
runs capture and applies the refresh. When syncing a test run with selected
shots or devices, pass `--allow-partial`. The combined command sets it for you. Save editor changes
before syncing. If a Device layer is added, removed or replaced, regenerate
the mapping to a new file using `--config`, update its paths, and replace the
old mapping once reviewed. A layout or caption edit can keep the same mapping.

## 4. Deliver through App Store Connect (optional)

1. In App Store Connect, create or identify the iOS app record with the
   matching bundle ID. Note its numeric **Apple ID** under App Information.
   In AppScreens, create or select the corresponding app using that Apple ID
   and associate the screenshot projects with it.
2. Link a saved Apple connection in AppScreens if your account already has one
   that can access this app. Otherwise, add the Apple key through AppScreens’
   secure credential setup. A **Team** key uses the Key ID, Issuer ID and
   `.p8` from **Users and Access → Integrations → App Store Connect API**.
   An **Individual** key uses its Key ID and `.p8` with no Issuer ID.
   Save the credential to the AppScreens app and run its connection test.
   The test verifies app access. Apple also checks write permissions and
   listing editability when you deliver screenshots.
   [AppScreens credential and upload guide](https://appscreens.com/developers/guides)
   [Apple API key setup](https://developer.apple.com/help/app-store-connect/get-started/app-store-connect-api/)
3. Review the rendered designs in AppScreens. Export for the Apple store with
   the intended pages, sizes and languages. Use a current export after each
   refresh. Preview the delivery and verify the app, listing, version,
   languages, slots and **Replace** or **Append** choice. For several projects,
   check the slots affected by each delivery before confirming it.
4. Confirm the delivery in AppScreens, then check the screenshots on the
   intended version in App Store Connect after Apple processes the images.
   Review submission and release are separate actions in App Store Connect.

The Apple credential lives in AppScreens. The local Projects-only key is for
refreshing designs. Keep both out of recipes, Git and chat. Capture and sync end
at the editable designs. Store export and delivery use the AppScreens UI or its
connected tools. [AppScreens export and delivery reference](https://appscreens.com/developers/reference)

If you’re using the AppScreens connector, you can give your coding agent this
handoff once the PNGs are ready:

> Set up AppScreens for this app using the captures in
> `build/screenshots/<run>`. The App Store Connect Apple ID is <Apple ID>.
> Use the sizes and locales for this app’s listing. Set up the editable
> projects, help me link and validate the Apple connection, and give me the
> project IDs for the local mapping. Preview the export and store destination
> for my approval before sending any screenshots.
