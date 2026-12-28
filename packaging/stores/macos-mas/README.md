# Mac App Store build: Store metadata

These files are used only by the Mac App Store (`.mas`) build of the desktop launcher: `packaging/macos/build-mas.sh` (assembly)
and `packaging/macos/sign-mas.sh` (signing). No other build reads them. See `docs/release/MAC_APP_STORE.md` section 13.

| File | Used for | How |
|---|---|---|
| `app.entitlements.plist` | the main executable (the launcher, signed as the bundle) | `app-sandbox`, `network.client`, `network.server`, `files.user-selected.read-only`, `files.bookmarks.app-scope`. In the real signing, `sign-mas.sh` adds `com.apple.application-identifier` and `com.apple.developer.team-identifier` from the provisioning profile, after checking the profile is a Mac App Store profile of this bundle identifier. |
| `sidecar.entitlements.plist` | the nested executable `Contents/MacOS/redevops-sidecar` | `app-sandbox` + `inherit` only. Libraries in `Contents/Frameworks` are signed with no entitlements. |
| `Info.plist.additions.plist` | merged into `Contents/Info.plist` after the bundler (`mas_bundle.py info`) | `CFBundleShortVersionString` 1.0 (the App Store Connect version), category Business, `LSMinimumSystemVersion` 12.0 (arm64 only), `ITSAppUsesNonExemptEncryption` false, copyright, `NSLocalNetworkUsageDescription` (the Apps view's status check of a private network address), `CFBundleDocumentTypes` for `public.folder` (role Viewer, rank None: Open With and a folder dropped on the Dock icon). `CFBundleVersion` is the build number given to `build-mas.sh`. |
| `PrivacyInfo.xcprivacy` | copied to `Contents/Resources/PrivacyInfo.xcprivacy` | no tracking, no tracking domains, no collected data; required-reason entries for file timestamps (C617.1, 3B52.1), system boot time (35F9.1) and disk space (E174.1). |

Not here on purpose: the Developer ID entitlements (`packaging/macos/sidecar.entitlements.plist`, which uses
`disable-library-validation`; the Store build never needs it because one identity signs every file), any provisioning profile
(the owner passes its path), and any `NSAppTransportSecurity` exception (none is needed: the launcher reaches 127.0.0.1 over its
own sockets, which App Transport Security does not govern).

Check commands (local, ad hoc):

    plutil -lint *.plist PrivacyInfo.xcprivacy
    python3 -I ../../macos/mas_bundle.py check <signed .app> --bundle-id io.redevops.agentic-apps.r0prime.mas \
        --additions Info.plist.additions.plist --signed --app-entitlements <as signed> --sidecar-entitlements sidecar.entitlements.plist
