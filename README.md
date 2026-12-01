# GeoSim Mac

GeoSim Mac is a local desktop tool for testing CoreLocation, geofences, map UIs, and route tracking on your own iPhone. It keeps one Apple Developer Services location session open over a root-free tunnel. The app runs on a loopback port and opens in a macOS window, with the default browser as a fallback.

## Install and launch

Use macOS on Apple Silicon or Intel with Python 3.11 or newer. The device bridge targets iOS 17.4 and later. The pinned pymobiledevice3 version is 11.67.2.

```sh
./scripts/setup.sh
./Start\ GeoSim\ Mac.command
```

You can double-click **Start GeoSim Mac.command** in Finder. It creates the local environment on first launch if needed. If Python is missing, install it with `brew install python@3.12`. To use the browser, run the launcher with `--browser`. Quit the native window or press **Control-C** in Terminal to stop the local server. In browser mode, the server also exits after the tab disappears and the reconnection grace period elapses.

For a phone-free session, run `GEOSIM_MOCK=1 ./Start\ GeoSim\ Mac.command`. The mock iPhone connects automatically and all location writes stay in memory. Map tiles, route planning and submitted searches still use their normal providers.

## First-time iPhone setup over USB

1. Unlock the iPhone, connect it to the Mac with a data cable, and tap **Trust** on the iPhone if prompted. If necessary, select the iPhone in Finder to start pairing.
2. On the phone, open **Settings → Privacy & Security → Developer Mode**, turn it on, restart, then unlock and tap **Turn On**. If the switch is missing, choose the iPhone in GeoSim Mac and use **Device Setup → Reveal Developer Mode**. [Apple Developer Mode guide](https://developer.apple.com/documentation/xcode/enabling-developer-mode-on-a-device)
3. Select the USB device in GeoSim Mac, leave **Auto No-Root** selected, and click **Connect**. If the app reports that DVT is unavailable and requests the Developer Disk Image, use **Device Setup → Mount DDI** and reconnect.

## Connect over Wi-Fi

1. Connect and trust the iPhone over USB once, then select its **USB** entry in GeoSim Mac.
2. Open **Device Setup → Enable Wi-Fi**. This turns on the iPhone’s wireless developer connection and keeps its pairing record in pymobiledevice3’s local pairing cache. Keep the phone unlocked and put both devices on the same Wi-Fi network.
3. Select the **Wi-Fi** entry and click **Connect**. You can unplug the cable once Wi-Fi is enabled. Leave **Auto No-Root** selected for the direct wireless tunnel.

GeoSim Mac checks for paired iPhones through Bonjour and Finder’s device service. If macOS asks, grant GeoSim Mac **Local Network** access. On a guest network that blocks devices from talking to each other, use a shared private Wi-Fi network. Developer Services use USB or an IP connection over Wi-Fi. Bluetooth pairing by itself can’t carry that connection. [Apple’s wireless developer setup](https://developer.apple.com/documentation/xcode/managing-your-simulated-and-physical-devices-in-device-hub)

## Use GeoSim Mac

- **Static Pin**. GeoSim Mac opens with Cumming, Georgia selected. Search by business, landmark, or address, click the map, or enter signed latitude and longitude. Use the arrow keys and Return to pick a suggestion. Click **Set Location** to apply it. Selecting a map point or search result alone does not apply it.
- **Route**. Choose a start, destination, and any intermediate points. **Use Simulated Start** copies your current simulated position. Select **Drive** or **Walk**, then **Plan Route → Play Route**. If OSRM cannot plan the route, the preview shows a dashed, straight-line path through your points. **Follow Route ETA** is on by default and uses the navigation provider’s segment and turn estimates. Drive mode respects mapped speed limits when Valhalla can match the route exactly. The app extends the ETA if it needs more time to stay under those limits. Turn off **Follow Route ETA** to use the 3–75 mph slider and optional speed variance. If there is no route timing, the app uses manual pace. The end behavior can hold, loop, or reverse along the same geometry.
- **Pause Location**. For routes, pause sends and holds the current interpolated point. **Resume Location** continues from that point. Enable **Natural GPS Drift** for a 1–2 m offset every four seconds while static or paused. **Stop** ends route playback and holds the last position. GeoSim Mac sends up to four route updates per second over the same device session. Speed, heading, remaining distance, and ETA describe playback.
- **Saved Presets**. Name and save a static pin or a set of route points and its routing profile. Click the preset name to load it, or use **Rename** or **Delete**. A loaded route requests fresh geometry. Presets are stored in `data/presets.json` when running from source and `~/Library/Application Support/GeoSim Mac/data/presets.json` in the packaged app. `GEOSIM_DATA_DIR` can point the app at a different data folder.
- **Restore Real GPS**. Click it to stop playback, clear the simulated location, and close the DVT location session. GeoSim Mac will open a fresh session when you apply another point. If the device disconnects during playback, reconnect the same device to restore the last confirmed point, then resume or clear.

## Map services

Leaflet ships with the app. OpenStreetMap tiles provide the basemap, and the map appearance button switches between dark and light styles. Place suggestions use Photon with a map-view bias, a short debounce, caching, and rate limiting. When suggestions are unavailable, submit a search with Return to use Nominatim. Driving routes use public OSRM and walking routes use the FOSSGIS foot routing profile. Drive mode also asks Valhalla for posted limits on routes it can match exactly. Unknown limits use the routing estimate. The estimate is based on map data and does not promise live traffic or signal timing. Those services receive map tile requests, search text or route points as needed. A requested DDI mount can fetch the developer image and contact Apple for personalization. [OpenStreetMap tile usage policy](https://operations.osmfoundation.org/policies/tiles/) · [Photon](https://github.com/komoot/photon) · [Nominatim usage policy](https://operations.osmfoundation.org/policies/nominatim/) · [FOSSGIS routing](https://routing.openstreetmap.de/about.html)

For custom service deployments, use `GEOSIM_PHOTON_URL` and `GEOSIM_NOMINATIM_URL` for search endpoints or `GEOSIM_OSRM_DRIVE` and `GEOSIM_OSRM_WALK` for OSRM base URLs. `GEOSIM_VALHALLA_URL` overrides the speed-limit provider. Static coordinates, playback of an existing preview, and saved presets can be used without the public APIs.

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| No iPhone listed | Unlock it, inspect the USB cable, and check that Finder lists the phone. Quit any other app managing the device if the connection is busy. |
| Developer Mode is off | Reveal the setting from **Device Setup**, then finish enabling it on the phone. |
| DVT is unavailable | Try **Mount DDI** with the phone unlocked. If an image must be downloaded, this can take time. Reconnect after it completes. |
| The no-root tunnel fails | Leave the phone connected. If you want to run the fallback, use `sudo "$PWD/.venv/bin/pymobiledevice3" remote tunneld` from the repository root in a separate Terminal. Select **Tunneld Fallback** and reconnect. Stop that separately started daemon with **Control-C** when you finish. |
| The device disconnected during playback | Reconnect the iPhone, click **Connect**, and either **Resume Location** or **Restore Real GPS**. |
| The packaged window fails to open | Run its startup check below and see `~/Library/Logs/GeoSim Mac/launcher.log` for launcher errors. |

## Tests and standalone app

```sh
GEOSIM_MOCK=1 .venv/bin/python -m pytest -q
.venv/bin/python desktop_launcher.py --self-test
./scripts/build_mac_app.sh
"dist/GeoSim Mac.app/Contents/MacOS/GeoSim Mac" --self-test
```

The build script puts **GeoSim Mac.app** under `dist/` and runs the bundled self-test. Open it in Finder with `open "dist/GeoSim Mac.app"`. The app bundles Python and the frontend and targets the architecture of the build interpreter. Build on the architecture you intend to run. The local build is ad hoc signed by PyInstaller.

## iPhone route preview

The separate **GeoSim Preview** iOS app plays a route on its own map after a one-time Xcode install. See [the iPhone preview guide](ios/README.md).
