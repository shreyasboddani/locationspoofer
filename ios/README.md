# GeoSim Preview for iPhone

GeoSim Preview is a native SwiftUI app for trying mapped driving and walking routes. It opens in Cumming, Georgia. Search for a destination or tap the map, plan the route, then play, pause, or replay it. It uses Apple Maps geometry and estimated duration to animate the pin inside the app.

You only need the Mac for the initial development install. Apple Maps needs an internet connection to find new places and routes. The preview runs in the foreground and pauses when you leave the app. System-wide developer location testing remains in GeoSim Mac.

## Install from Xcode

1. Install full Xcode with iOS platform support. In **Xcode → Settings → Apple Accounts**, sign in to your Apple Account.
2. Open `GeoSimPreview.xcodeproj`. Select the **GeoSimPreview** target and choose your team under **Signing & Capabilities**. Change the bundle identifier if Xcode says it is already in use.
3. When ready, select your paired iPhone as the run destination, then click **Run**. After the installation finishes, you can open **GeoSim Preview** from the iPhone’s Home Screen. An app provisioned through a free Personal Team may need to be reinstalled after seven days.

[Apple’s Xcode device installation instructions](https://developer.apple.com/documentation/xcode/running-your-app-on-simulated-or-physical-devices) · [Apple account provisioning limits](https://developer.apple.com/help/account/basics/about-your-developer-account)

To keep your Personal Team setting on your Mac, put `DEVELOPMENT_TEAM = YOUR_TEAM_ID` in `Signing.local.xcconfig` alongside the project. Git ignores that file.
