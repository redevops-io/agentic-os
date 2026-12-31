# Source offers of Mac App Store builds

Some Mac App Store builds were uploaded before the build pipeline put `SOURCE-OFFER.md` in their Licenses folder. The offer for each of those builds is kept here. Each file is what the generator (`packaging/sbom/generate_source_offer.py --flavour mas --platform macos`) renders from that build's own SBOM and build manifest. Files are committed unchanged, with their sha256 below.

| Build | Source commit | SBOM sha256 (pass 1, as in the build's about.json) | File | File sha256 |
|---|---|---|---|---|
| rAIls Apps 0.1.12, App Store build 6 | `ee29a1e947c36cf0519818b724c7c5d0f426d9a7` | `04cd648d5a9c9aeb99c6af6b97aede013f2a4b3e5c886cdc10ec3d15dea129e5` | [SOURCE-OFFER-mas-0.1.12-build6.md](SOURCE-OFFER-mas-0.1.12-build6.md) | `c17dd83b035bb4e803c663a1a9eeeadca6c403a1763dbd688f1fd65ab56074ca` |
| rAIls Apps 0.1.12, App Store build 7 | `dbf9572884c331cd185b43b05e337de7890bce18` | `d0fca08c5a639c373a780e1a452ec3024ff6c2abe953d0d59f8952a402f198d8` | [SOURCE-OFFER-mas-0.1.12-build7.md](SOURCE-OFFER-mas-0.1.12-build7.md) | `a2eb85b48dd6606cdf6f1d211def437ff3c9c75896973c41d737564ce4d4df5d` |
| rAIls Apps 0.1.12, App Store build 9 | `29e29c73fc8e2941f107db9954f6d668b0a6640e` | `32002c9385e985e9d4162fd099f2fa0b03b5d1e2ef99fddb22ad0c463568bb36` | [SOURCE-OFFER-mas-0.1.12-build9.md](SOURCE-OFFER-mas-0.1.12-build9.md) | `8a2e60b360e375f46049c057b9e97981fa4fcc390154bb816c5e9135f4386cb1` |

Build 7 and later also carry the same file as `SOURCE-OFFER.md` in their Licenses folder; the copy here is byte-identical, so the App Store listing can link to it.

The App Store listing of each build links to its file.
