# Source offers of Mac App Store builds

Some Mac App Store builds were uploaded before the build pipeline put `SOURCE-OFFER.md` in their Licenses folder. The offer for each of those builds is kept here. Each file is what the generator (`packaging/sbom/generate_source_offer.py --flavour mas --platform macos`) renders from that build's own SBOM and build manifest. Files are committed unchanged, with their sha256 below.

| Build | Source commit | SBOM sha256 (pass 1, as in the build's about.json) | File | File sha256 |
|---|---|---|---|---|
| rAIls Apps 0.1.12, App Store build 6 | `ee29a1e947c36cf0519818b724c7c5d0f426d9a7` | `04cd648d5a9c9aeb99c6af6b97aede013f2a4b3e5c886cdc10ec3d15dea129e5` | [SOURCE-OFFER-mas-0.1.12-build6.md](SOURCE-OFFER-mas-0.1.12-build6.md) | `c17dd83b035bb4e803c663a1a9eeeadca6c403a1763dbd688f1fd65ab56074ca` |

The App Store listing of each build links to its file.
