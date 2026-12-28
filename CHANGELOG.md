## [1.20.4](https://github.com/mini-app-polis/music-history-cog/compare/v1.20.3...v1.20.4) (2026-12-28)

### Bug Fixes

* **deps:** bump miniapppolis-common-utils to 9.35.1 ([bc1a386](https://github.com/mini-app-polis/music-history-cog/commit/bc1a386d659aca4e08dc2fe3cfd55757d85cd96f))
* **review:** address the review's findings on [#84](https://github.com/mini-app-polis/music-history-cog/issues/84) ([9ca66a3](https://github.com/mini-app-polis/music-history-cog/commit/9ca66a309d3ed17bd5505bdae6c58fc4236fe5f1))
* **swingstation:** let the backfill continue past refused sets ([8c46e02](https://github.com/mini-app-polis/music-history-cog/commit/8c46e02427554fc9069bbae28e0af6f231ed7078))

## [1.20.3](https://github.com/mini-app-polis/music-history-cog/compare/v1.20.2...v1.20.3) (2026-12-24)

### Bug Fixes

* **deps:** bump miniapppolis-common-utils to 9.35.0 ([77cfb4b](https://github.com/mini-app-polis/music-history-cog/commit/77cfb4b668984d4802b701b271e5f695484b24e3))

## [1.20.2](https://github.com/mini-app-polis/music-history-cog/compare/v1.20.1...v1.20.2) (2026-12-24)

### Bug Fixes

* **deps:** bump miniapppolis-common-utils to 9.34.1 ([63386ed](https://github.com/mini-app-polis/music-history-cog/commit/63386ed38c569d4c1d7c9953f0875bf3faabb8c2))

## [1.20.1](https://github.com/mini-app-polis/music-history-cog/compare/v1.20.0...v1.20.1) (2026-12-24)

### Bug Fixes

* **live-history:** retry a failed send, and send the two newest history files ([a85cf44](https://github.com/mini-app-polis/music-history-cog/commit/a85cf443a9a52343548be8aa4529cf0804898ffa))
* **process-new-files:** refuse a set file whose name has no real date and venue ([3ac3d38](https://github.com/mini-app-polis/music-history-cog/commit/3ac3d38347c8cfbe72f1df619163f2bb2f6b77ee))
* **rematch:** take every recent set in turn ([eb7adb3](https://github.com/mini-app-polis/music-history-cog/commit/eb7adb3d829cbe874bbd49f224dadf5b2b5ef3ef))

# [1.20.0](https://github.com/mini-app-polis/music-history-cog/compare/v1.19.1...v1.20.0) (2026-12-23)

### Features

* **tidal:** use the owner's chosen track for songs the names cannot match ([018ff01](https://github.com/mini-app-polis/music-history-cog/commit/018ff019f52bbc30a51c48e361dae6c6ee93f13d))

## [1.19.1](https://github.com/mini-app-polis/music-history-cog/compare/v1.19.0...v1.19.1) (2026-12-23)

### Bug Fixes

* **deps:** bump miniapppolis-common-utils to 9.34.0 ([a28a1c4](https://github.com/mini-app-polis/music-history-cog/commit/a28a1c407e496c68e09cb7fed3ffdaf12570fb91))
* **review:** address the review's findings on [#73](https://github.com/mini-app-polis/music-history-cog/issues/73) ([a872df7](https://github.com/mini-app-polis/music-history-cog/commit/a872df75c993a0d0cf5966d425b31fe76015f04d))
* **tidal:** match artists spelled a little differently and prefer the featured artist and length the set names ([633fb64](https://github.com/mini-app-polis/music-history-cog/commit/633fb64f1886f379026b2a0602bbf28ebb0d1ce1))

# [1.19.0](https://github.com/mini-app-polis/music-history-cog/compare/v1.18.1...v1.19.0) (2026-12-23)

### Bug Fixes

* **deps:** bump miniapppolis-common-utils to 9.33.0 ([4ef75bf](https://github.com/mini-app-polis/music-history-cog/commit/4ef75bf7718e80af2204e5b7f2a04aacd04652d6))
* **tidal:** ignore The in artist names and prefer the song itself over an unnamed remix or live version ([2df37b8](https://github.com/mini-app-polis/music-history-cog/commit/2df37b85d65d4f13d62b18bb2cd08c6bcf5d65ff))

### Features

* **playlists:** read each list once a run, mark unfinished playlists, match TIDAL by artist and title ([b7512ae](https://github.com/mini-app-polis/music-history-cog/commit/b7512ae1a839cd4a2f9cb9062f256ee978d6519b))

## [1.18.1](https://github.com/mini-app-polis/music-history-cog/compare/v1.18.0...v1.18.1) (2026-12-23)

### Bug Fixes

* **deps:** bump miniapppolis-common-utils to 9.32.0 ([1217e47](https://github.com/mini-app-polis/music-history-cog/commit/1217e47802a9afe27b5aa7366bbd261d7fca996b))

# [1.18.0](https://github.com/mini-app-polis/music-history-cog/compare/v1.17.0...v1.18.0) (2026-12-23)

### Features

* **swingstation:** log DJ bookings that calendar_start skips for being on another date ([fd5fd27](https://github.com/mini-app-polis/music-history-cog/commit/fd5fd27bcffce4158204d1af62b1c262f21fa012))

# [1.17.0](https://github.com/mini-app-polis/music-history-cog/compare/v1.16.1...v1.17.0) (2026-12-23)

### Bug Fixes

* **swingstation:** start a late-night set at its first track when its booking began the evening before ([3444431](https://github.com/mini-app-polis/music-history-cog/commit/34444313b32f631d8b54eb432dd63ff4c7b5c59b))
* **swingstation:** take a corrected start time for a published set ([652dea8](https://github.com/mini-app-polis/music-history-cog/commit/652dea88c8c603acb22f091b7d83670fd2c10303))

### Features

* **swingstation:** publish late-night sets on their real date and start time ([2eee2c1](https://github.com/mini-app-polis/music-history-cog/commit/2eee2c1ae5fd5b5bc04879af840eac0218b26778))

## [1.16.1](https://github.com/mini-app-polis/music-history-cog/compare/v1.16.0...v1.16.1) (2026-12-21)

### Bug Fixes

* **ingest:** read play times from a column headed Play Time ([ebfc3a2](https://github.com/mini-app-polis/music-history-cog/commit/ebfc3a2bda2dfcf64a71fd7d9cc8df630399c62c))

# [1.16.0](https://github.com/mini-app-polis/music-history-cog/compare/v1.15.2...v1.16.0) (2026-12-21)

### Bug Fixes

* **deps:** bump miniapppolis-common-utils to 9.31.2 ([02d66d1](https://github.com/mini-app-polis/music-history-cog/commit/02d66d15b322e35eef1aec8cf1069d2cef08840c))
* **repair:** leave sets with no songs alone, and match TIDAL on lengths stored as hours ([a2caa24](https://github.com/mini-app-polis/music-history-cog/commit/a2caa2456bfc06d1302ee64775d184983ab1d25f))
* **repair:** read a day's -01 and -02 sets as sets of that day ([a87adf8](https://github.com/mini-app-polis/music-history-cog/commit/a87adf86b9afce6e132e1959f2cf97fc0709805a))

### Features

* read text after a spaced dash in a set's name as a detail, not its venue ([b45cc72](https://github.com/mini-app-polis/music-history-cog/commit/b45cc728c2141389399ebe762b4f9eab91d89b5a))

## [1.15.2](https://github.com/mini-app-polis/music-history-cog/compare/v1.15.1...v1.15.2) (2026-12-21)

### Bug Fixes

* **deps:** bump miniapppolis-common-utils to 9.31.1 ([425ded5](https://github.com/mini-app-polis/music-history-cog/commit/425ded5fed555581e230f18d729667cedb213c91))

## [1.15.1](https://github.com/mini-app-polis/music-history-cog/compare/v1.15.0...v1.15.1) (2026-12-21)

### Bug Fixes

* **deps:** require common-python-utils 9.31.0 for the Spotify rate-limit fix ([758d6fc](https://github.com/mini-app-polis/music-history-cog/commit/758d6fcab667ffce47e757395a173c405dd3d59b))
* leave Spotify alone for the run while it is rate-limited, so TIDAL still repairs ([0894394](https://github.com/mini-app-polis/music-history-cog/commit/0894394802768751e013d43999ccbce53f651794))

# [1.15.0](https://github.com/mini-app-polis/music-history-cog/compare/v1.14.0...v1.15.0) (2026-12-21)


### Bug Fixes

* **deps:** bump miniapppolis-common-utils to 9.30.0 ([e463a08](https://github.com/mini-app-polis/music-history-cog/commit/e463a082f3c147b0adf3434b059e304806d9da22))
* **swingstation:** build the backfill's publishing record as one typed dict ([2be1dc0](https://github.com/mini-app-polis/music-history-cog/commit/2be1dc0b3a2589461848f0e2ce2f6cb14ee38a55))


### Features

* **swingstation:** record where each set was played, and backfill start times and places ([1ebc065](https://github.com/mini-app-polis/music-history-cog/commit/1ebc0653a4c60b9beab1792a93abefd18b5bb0ae))

# [1.14.0](https://github.com/mini-app-polis/music-history-cog/compare/v1.13.1...v1.14.0) (2026-12-20)


### Features

* **swingstation:** script to correct sets published at the default start time ([d9eb61f](https://github.com/mini-app-polis/music-history-cog/commit/d9eb61f4c05161432a98c6d3e8e5e38864ae85ea))

## [1.13.1](https://github.com/mini-app-polis/music-history-cog/compare/v1.13.0...v1.13.1) (2026-12-20)


### Bug Fixes

* **repair:** sets that match nothing never stop the backfill ([29b113c](https://github.com/mini-app-polis/music-history-cog/commit/29b113cb671d2517b133c6018b1ac376235149c3))
* **swingstation:** sets that cannot be published never stop the pass ([81a44f5](https://github.com/mini-app-polis/music-history-cog/commit/81a44f583db8654eb090b82746ac825b39a9a976))

# [1.13.0](https://github.com/mini-app-polis/music-history-cog/compare/v1.12.4...v1.13.0) (2026-12-20)


### Bug Fixes

* **deps:** build against the released miniapppolis-common-utils 9.29.0 ([df6789d](https://github.com/mini-app-polis/music-history-cog/commit/df6789d440fd532bc9494cd24cb8fa3ebd5043ba))


### Features

* **swingstation:** resolve venues, events and locations through the alias list ([9f9fffb](https://github.com/mini-app-polis/music-history-cog/commit/9f9fffbcc4c93f772fcf5c8ea62be48442897534))

## [1.12.4](https://github.com/mini-app-polis/music-history-cog/compare/v1.12.3...v1.12.4) (2026-12-20)


### Bug Fixes

* **swingstation:** match venues to events ignoring spaces and punctuation ([7e6621b](https://github.com/mini-app-polis/music-history-cog/commit/7e6621b23b82376c7fa6c3cff73d1a199d7420f0))

## [1.12.3](https://github.com/mini-app-polis/music-history-cog/compare/v1.12.2...v1.12.3) (2026-12-20)


### Bug Fixes

* **deps:** bump miniapppolis-common-utils to 9.28.0 ([3409b2f](https://github.com/mini-app-polis/music-history-cog/commit/3409b2f4754dd0690d8ed8daf2e8de7094029404))
* **swingstation:** start a set without play times at the day's first DJ booking ([86d9abe](https://github.com/mini-app-polis/music-history-cog/commit/86d9abebcaf25bea246bd2a643b5f45f723a2eaa))
* **swingstation:** start sets at the venue's local time, from its address ([fd504a1](https://github.com/mini-app-polis/music-history-cog/commit/fd504a1ce5c9d3b15771ec30865f1da301cf0f58))

## [1.12.2](https://github.com/mini-app-polis/music-history-cog/compare/v1.12.1...v1.12.2) (2026-12-20)


### Bug Fixes

* **deps:** bump miniapppolis-common-utils to 9.27.1 ([a31bfb5](https://github.com/mini-app-polis/music-history-cog/commit/a31bfb5041adb54a004bff7b2237f28d58c35e21))
* **deps:** bump the minor-and-patch group with 2 updates ([a3cb0ef](https://github.com/mini-app-polis/music-history-cog/commit/a3cb0ef157c2fa56cc66c0f667d32c2d9cdc7d6c))
* **swingstation:** place sets without play times by the day's one located calendar event ([c2af418](https://github.com/mini-app-polis/music-history-cog/commit/c2af41891774692161259884b24b3ae3cf0c09f9))

## [1.12.1](https://github.com/mini-app-polis/music-history-cog/compare/v1.12.0...v1.12.1) (2026-12-18)


### Bug Fixes

* **deps:** bump miniapppolis-common-utils to 9.27.0 ([8e749ea](https://github.com/mini-app-polis/music-history-cog/commit/8e749ea8be218e926cdc0d0ab1ffc1a70dcb325e))

# [1.12.0](https://github.com/mini-app-polis/music-history-cog/compare/v1.11.0...v1.12.0) (2026-12-18)


### Features

* **tidal:** add seed_tidal_radio to fill the TIDAL radio from the newest set playlists ([970480e](https://github.com/mini-app-polis/music-history-cog/commit/970480efc571c546e82ed3892d2185f19be8a4e8))

# [1.11.0](https://github.com/mini-app-polis/music-history-cog/compare/v1.10.1...v1.11.0) (2026-12-18)


### Bug Fixes

* read sets through the API client with retries and log the rename plan instead of printing it ([b16b6ce](https://github.com/mini-app-polis/music-history-cog/commit/b16b6ce7fa33c27869fdaad89cd13a53fc0416f2)), closes [#24](https://github.com/mini-app-polis/music-history-cog/issues/24) [#28](https://github.com/mini-app-polis/music-history-cog/issues/28) [#29](https://github.com/mini-app-polis/music-history-cog/issues/29) [#30](https://github.com/mini-app-polis/music-history-cog/issues/30)


### Features

* backfill Spotify and TIDAL playlists over the whole history and SwingStation from 2026, skipping sets with no matches ([715502b](https://github.com/mini-app-polis/music-history-cog/commit/715502bd5881bc74f3d9ecf9eb20ede6125cb441))
* backfill Spotify and TIDAL playlists over the whole history and SwingStation from 2026, skipping sets with no matches ([caf3691](https://github.com/mini-app-polis/music-history-cog/commit/caf36913966d8b7bd83b3cf5fa29011ead4a65cf))

## [1.10.1](https://github.com/mini-app-polis/music-history-cog/compare/v1.10.0...v1.10.1) (2026-12-17)


### Bug Fixes

* skip a set Spotify cannot match without taking a SwingStation slot, and count it instead of failing ([def534c](https://github.com/mini-app-polis/music-history-cog/commit/def534cc3ac3f5f76488d5a6e9a2fc9b7326d195))

# [1.10.0](https://github.com/mini-app-polis/music-history-cog/compare/v1.9.0...v1.10.0) (2026-12-17)


### Features

* add a one-time rename of the old 'History Set' Spotify playlists to their sets' names ([7a05ce1](https://github.com/mini-app-polis/music-history-cog/commit/7a05ce1a037c56648229ebdfb67ef2c7bbc1333c))

# [1.9.0](https://github.com/mini-app-polis/music-history-cog/compare/v1.8.0...v1.9.0) (2026-12-17)


### Bug Fixes

* **deps:** bump miniapppolis-common-utils to 9.26.0 ([4c567c8](https://github.com/mini-app-polis/music-history-cog/commit/4c567c856632bc3b2cafa87dc1dffa3194c060c1))


### Features

* look up a calendar location that is only a place name with the Places API ([bb4ba6f](https://github.com/mini-app-polis/music-history-cog/commit/bb4ba6f02b85d01162601b1aafd85474f1b25990))

# [1.8.0](https://github.com/mini-app-polis/music-history-cog/compare/v1.7.0...v1.8.0) (2026-12-17)


### Features

* create new SwingStation events from the calendar event's address, and skip unplaced venues without taking a slot ([af23f0f](https://github.com/mini-app-polis/music-history-cog/commit/af23f0f839a33bb7a8fa16d3fd5ee46d75c0c34b))
* create Swingle Bell Rock on SwingStation as a convention in Morristown ([87e38da](https://github.com/mini-app-polis/music-history-cog/commit/87e38dae20c64222f605aef210b5be9763f76af1))

# [1.7.0](https://github.com/mini-app-polis/music-history-cog/compare/v1.6.1...v1.7.0) (2026-12-17)


### Bug Fixes

* **ci:** run the release check without the coverage floor ([3461061](https://github.com/mini-app-polis/music-history-cog/commit/34610614e666f4eae3e25aeadcebbdc2079cc13e))
* **deps:** bump miniapppolis-common-utils to 9.25.0 ([ca47b73](https://github.com/mini-app-polis/music-history-cog/commit/ca47b731602b72d71f682b34f67cc43b2cc9af44))
* **deps:** bump miniapppolis-common-utils to 9.25.1 ([0a4d754](https://github.com/mini-app-polis/music-history-cog/commit/0a4d754f1e716f84e66321d542b445b86e6d81f7))


### Features

* **ci:** deploy to the development function and smoke-check it in a release check ([109b4df](https://github.com/mini-app-polis/music-history-cog/commit/109b4df084ab9ffa8d86a0aa083d3e2dc6086301))

## [1.6.1](https://github.com/mini-app-polis/music-history-cog/compare/v1.6.0...v1.6.1) (2026-12-16)


### Bug Fixes

* log a TIDAL client that cannot start as a warning, and document the TIDAL and SwingStation settings ([d535332](https://github.com/mini-app-polis/music-history-cog/commit/d535332a5f6e5418ea83751ec94357a4a4e46bec))

# [1.6.0](https://github.com/mini-app-polis/music-history-cog/compare/v1.5.0...v1.6.0) (2026-12-16)


### Features

* re-match recent sets daily, refill playlists that gain tracks and republish them to SwingStation ([169b8bf](https://github.com/mini-app-polis/music-history-cog/commit/169b8bfd6ed41ffb6a9c6f1419117e91a2c2b951))

# [1.5.0](https://github.com/mini-app-polis/music-history-cog/compare/v1.4.0...v1.5.0) (2026-12-16)


### Features

* read SwingStation stats every six hours and store them in the API ([d439cfd](https://github.com/mini-app-polis/music-history-cog/commit/d439cfd44fee5038f8b7267454ca6d6817049c90))

# [1.4.0](https://github.com/mini-app-polis/music-history-cog/compare/v1.3.0...v1.4.0) (2026-12-16)


### Bug Fixes

* **deps:** bump miniapppolis-common-utils to 9.23.0 ([bd315fe](https://github.com/mini-app-polis/music-history-cog/commit/bd315fec47b8b51d2520aff46c8f2f0718c3ac84))
* **deps:** bump miniapppolis-common-utils to 9.24.0 ([dd56403](https://github.com/mini-app-polis/music-history-cog/commit/dd56403463c453089e94366a849fd6c23ded46ba))


### Features

* publish sets to SwingStation, newest first, and backfill the history ([62c694d](https://github.com/mini-app-polis/music-history-cog/commit/62c694d2bd5119a4353f8e1019701ad1997df046))

# [1.3.0](https://github.com/mini-app-polis/music-history-cog/compare/v1.2.0...v1.3.0) (2026-12-16)


### Bug Fixes

* **deps:** bump miniapppolis-common-utils to 9.22.0 ([14265a5](https://github.com/mini-app-polis/music-history-cog/commit/14265a5afe2a699c79b6de23464078167337d734))


### Features

* trim the TIDAL radio playlist to its newest 200 tracks ([7ae6299](https://github.com/mini-app-polis/music-history-cog/commit/7ae629936cb598bbd2418a2ac4f0f0e023fecd6c))

# [1.2.0](https://github.com/mini-app-polis/music-history-cog/compare/v1.1.0...v1.2.0) (2026-12-16)


### Features

* repair missing TIDAL playlists and backfill every set since 2026-01-01 ([23c7541](https://github.com/mini-app-polis/music-history-cog/commit/23c75410b57724b0001e1e1e03ece092fc33f2ca))

# [1.1.0](https://github.com/mini-app-polis/music-history-cog/compare/v1.0.1...v1.1.0) (2026-12-16)


### Bug Fixes

* **deps:** bump miniapppolis-common-utils to 9.20.0 ([21f4dcc](https://github.com/mini-app-polis/music-history-cog/commit/21f4dcc68edf7684e299916a3c9562ffd9d8d963))
* **deps:** bump miniapppolis-common-utils to 9.21.0 ([4dac5ce](https://github.com/mini-app-polis/music-history-cog/commit/4dac5ce45d514e60bdb05151076cd3a5c143fd00))


### Features

* publish each set to TIDAL alongside Spotify, with the radio playlist and the TIDAL playlist snapshot ([afece90](https://github.com/mini-app-polis/music-history-cog/commit/afece9002f416e35bdf0c44239ff27b89b66db0e))

## [1.0.1](https://github.com/mini-app-polis/music-history-cog/compare/v1.0.0...v1.0.1) (2026-12-15)


### Bug Fixes

* make PIPE-005 exemption whole-rule and describe the trash-update false positive ([4b62aa5](https://github.com/mini-app-polis/music-history-cog/commit/4b62aa5cc8ddc37614de91c4405d7f972e8bf564))

# 1.0.0 (2026-12-15)


### Features

* music-history-cog takes deejay-cog's set-history side (process-new-files, ingest-live-history, Spotify sync, repair, local summary and collection tools) with the canonical pipeline deploying the deejay function ([aa90476](https://github.com/mini-app-polis/music-history-cog/commit/aa9047670c77904361b9a22416df3a1b848cc065))
