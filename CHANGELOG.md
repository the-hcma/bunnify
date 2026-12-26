# Changelog

## [1.9.1](https://github.com/the-hcma/bunnify/compare/bunnify-v1.9.0...bunnify-v1.9.1) (2026-12-26)


### Bug Fixes

* **ci:** sync the desloppify wrapper with the canonical runner ([#705](https://github.com/the-hcma/bunnify/issues/705)) ([bbfa227](https://github.com/the-hcma/bunnify/commit/bbfa227b70e4b127e0f3199cd6c48e7844baea96))

## [1.9.0](https://github.com/the-hcma/bunnify/compare/bunnify-v1.8.0...bunnify-v1.9.0) (2026-12-20)


### Features

* **spotty-bunny:** add Ctrl-R history search with fzf backend ([#697](https://github.com/the-hcma/bunnify/issues/697)) ([8296eb7](https://github.com/the-hcma/bunnify/commit/8296eb7b66f3ab85869267a9b8bbb8597a8d1ad8))


### Bug Fixes

* detect a silent Spotty Bunny tap and align doctor diagnosis ([#702](https://github.com/the-hcma/bunnify/issues/702)) ([0384d5b](https://github.com/the-hcma/bunnify/commit/0384d5b2e125e3f2b749ed769f1b31b22a75cf42))
* run the uv lock assertion through the temp layout ([#701](https://github.com/the-hcma/bunnify/issues/701)) ([acc8626](https://github.com/the-hcma/bunnify/commit/acc862695428a9a721fa28997ef6817037ec724e))

## [1.8.0](https://github.com/the-hcma/bunnify/compare/bunnify-v1.7.2...bunnify-v1.8.0) (2026-12-16)


### Features

* **browser:** pin a profile by its signed-in account email ([#693](https://github.com/the-hcma/bunnify/issues/693)) ([0501d26](https://github.com/the-hcma/bunnify/commit/0501d26803521756f20316998cf5f2c8a094a3f3))


### Bug Fixes

* **ci:** run CI on pull_request and merge_group only, not on push ([#691](https://github.com/the-hcma/bunnify/issues/691)) ([96aeb8d](https://github.com/the-hcma/bunnify/commit/96aeb8d11d9c61d755b6c7619d3124a561c5beee))

## [1.7.2](https://github.com/the-hcma/bunnify/compare/bunnify-v1.7.1...bunnify-v1.7.2) (2026-12-12)


### Bug Fixes

* **deps:** batch updates including CVE fixes ([#685](https://github.com/the-hcma/bunnify/issues/685)) ([7dc022a](https://github.com/the-hcma/bunnify/commit/7dc022ace655b678230ceb887f719b3a068306b2))
* **spotty-bunny:** stop KeepAlive thrash on interpreter_moved ([#686](https://github.com/the-hcma/bunnify/issues/686)) ([#687](https://github.com/the-hcma/bunnify/issues/687)) ([66f68f2](https://github.com/the-hcma/bunnify/commit/66f68f2082341cfa7f7b3be7c2256ef70e0921f6))

## [1.7.1](https://github.com/the-hcma/bunnify/compare/bunnify-v1.7.0...bunnify-v1.7.1) (2026-12-11)


### Bug Fixes

* **links:** name the browser that took over the default in the alert ([#677](https://github.com/the-hcma/bunnify/issues/677)) ([6444009](https://github.com/the-hcma/bunnify/commit/64440097ee8ae6dd13743dc96606aef73de704b3))
* write LaunchAgent plists, seed files and the grant identity atomically ([#680](https://github.com/the-hcma/bunnify/issues/680)) ([3057c7e](https://github.com/the-hcma/bunnify/commit/3057c7e9c23b87643bacc1d1a6f1bf938e4ab62a))

## [1.7.0](https://github.com/the-hcma/bunnify/compare/bunnify-v1.6.2...bunnify-v1.7.0) (2026-12-11)


### Features

* **links:** ask when another app takes over as the default web browser ([#674](https://github.com/the-hcma/bunnify/issues/674)) ([3679716](https://github.com/the-hcma/bunnify/commit/367971632ea2baa3210d95df55842553fc31c040))


### Bug Fixes

* **upgrade:** warn when PyPI does not list a release GitHub already has ([#673](https://github.com/the-hcma/bunnify/issues/673)) ([d47ee32](https://github.com/the-hcma/bunnify/commit/d47ee32ef87f73b265cfd7d9c31ed4183bda73cd))

## [1.6.2](https://github.com/the-hcma/bunnify/compare/bunnify-v1.6.1...bunnify-v1.6.2) (2026-12-06)


### Bug Fixes

* **links:** say macOS asks twice when switching the default browser, and which scheme is left ([#668](https://github.com/the-hcma/bunnify/issues/668)) ([5fd2b39](https://github.com/the-hcma/bunnify/commit/5fd2b3969d8a9724893c951aa50f2f46f1b8a8ec))

## [1.6.1](https://github.com/the-hcma/bunnify/compare/bunnify-v1.6.0...bunnify-v1.6.1) (2026-12-06)


### Bug Fixes

* **release:** force 1.6.1 so the hardened PyPI verify step is exercised ([#664](https://github.com/the-hcma/bunnify/issues/664)) ([20106b5](https://github.com/the-hcma/bunnify/commit/20106b5252fff10183fee33dfb35605be8ecad75))

## [1.6.0](https://github.com/the-hcma/bunnify/compare/bunnify-v1.5.0...bunnify-v1.6.0) (2026-12-06)


### Features

* **doctor:** check the Links app's profiles, remembered list, environment and profile access ([#660](https://github.com/the-hcma/bunnify/issues/660)) ([a47dee2](https://github.com/the-hcma/bunnify/commit/a47dee20ea0340737e0f883e4ac4a671444224d1))
* **doctor:** offer to install Bunnify Links when several browser profiles exist ([#659](https://github.com/the-hcma/bunnify/issues/659)) ([e7642b5](https://github.com/the-hcma/bunnify/commit/e7642b5c981862151f635976811efeeda967e71f))


### Bug Fixes

* **doctor:** show codesign's reason, not its architecture note, when the signature fails ([#658](https://github.com/the-hcma/bunnify/issues/658)) ([2965347](https://github.com/the-hcma/bunnify/commit/2965347ed9bf4f715278c8ab4381f356021fca44))

## [1.5.0](https://github.com/the-hcma/bunnify/compare/bunnify-v1.4.0...bunnify-v1.5.0) (2026-12-06)


### Features

* **doctor:** check the Bunnify Links app and report the running server's build ([#652](https://github.com/the-hcma/bunnify/issues/652)) ([4acb276](https://github.com/the-hcma/bunnify/commit/4acb2765d5036f3502c3f8a426d19195da354d6d))
* **links:** switch the default browser back to Safari when uninstalling Bunnify Links ([#654](https://github.com/the-hcma/bunnify/issues/654)) ([ba696f7](https://github.com/the-hcma/bunnify/commit/ba696f79eef7e8ede625279479204ff6d3dfa59d))
* **spotty-bunny:** say where the server runs from, tailor the upgrade hint, copyable About and a diagnostics command ([#651](https://github.com/the-hcma/bunnify/issues/651)) ([28f76bd](https://github.com/the-hcma/bunnify/commit/28f76bdc1d3152d1fdff474a598f2fa91692c5de))


### Bug Fixes

* **links:** report an app whose bunnify is missing, not executable or without route ([#649](https://github.com/the-hcma/bunnify/issues/649)) ([641bde0](https://github.com/the-hcma/bunnify/commit/641bde03f6a4c37b20f98d70bd5659f27c9db014))
* **server-agent:** run the install that runs the command, not the first bunnify-server on PATH ([#648](https://github.com/the-hcma/bunnify/issues/648)) ([044b99d](https://github.com/the-hcma/bunnify/commit/044b99d0c8a714138758fc8a8782019d83122361))
* **upgrade:** refresh the agents in the upgraded bunnify, not with half-replaced modules ([#650](https://github.com/the-hcma/bunnify/issues/650)) ([2a619ac](https://github.com/the-hcma/bunnify/commit/2a619aca260c68d0e1aab050d61578e1ccb3d5b0))

## [1.4.0](https://github.com/the-hcma/bunnify/compare/bunnify-v1.3.0...bunnify-v1.4.0) (2026-12-04)


### Features

* macOS link handler app managed by Spotty Bunny ([#635](https://github.com/the-hcma/bunnify/issues/635)) ([c4c0ce7](https://github.com/the-hcma/bunnify/commit/c4c0ce70602ee7272a5208fffb2b64343e1bbaeb))
* onboarding, completion and docs for link routing ([#636](https://github.com/the-hcma/bunnify/issues/636)) ([d16d85e](https://github.com/the-hcma/bunnify/commit/d16d85ee463b56c1ffa4d8800525e7295c9997bc))
* route plain links to a browser profile with url_rules ([#634](https://github.com/the-hcma/bunnify/issues/634)) ([85adf96](https://github.com/the-hcma/bunnify/commit/85adf9622e4eaddea198aefb6a54bade4e394e9c))


### Documentation

* add bunnify-links agent skill ([#637](https://github.com/the-hcma/bunnify/issues/637)) ([90aba4b](https://github.com/the-hcma/bunnify/commit/90aba4bed4705082717b462aff9acb0cd50407d3))

## [1.3.0](https://github.com/the-hcma/bunnify/compare/bunnify-v1.2.0...bunnify-v1.3.0) (2026-11-12)


### Features

* default browser profile with per-machine defaults and macOS profile access checks ([#609](https://github.com/the-hcma/bunnify/issues/609)) ([287dbfd](https://github.com/the-hcma/bunnify/commit/287dbfd2b9b432aac7943c99b2e2efa25e7a4107))

## [1.2.0](https://github.com/the-hcma/bunnify/compare/bunnify-v1.1.2...bunnify-v1.2.0) (2026-11-10)


### Features

* **ci:** run uv through the temp layout ([#596](https://github.com/the-hcma/bunnify/issues/596)) ([aa8d572](https://github.com/the-hcma/bunnify/commit/aa8d5723926396055a235969a502d56bfaebd6cd))
* optional per-shortcut browser (Edge/Chrome) and profile ([#604](https://github.com/the-hcma/bunnify/issues/604)) ([e6ece5c](https://github.com/the-hcma/bunnify/commit/e6ece5c1593c395926f2bbca905d8870bd9882ba))


### Bug Fixes

* **test:** keep the test suite off the developer's real launchd and HOME ([#603](https://github.com/the-hcma/bunnify/issues/603)) ([05f2cdf](https://github.com/the-hcma/bunnify/commit/05f2cdfa6e3764d8830c7f7ff8b37b723c84c452))


### Documentation

* **agents:** point the merge instructions at scripts/dev/merge-stack ([#586](https://github.com/the-hcma/bunnify/issues/586)) ([30471a2](https://github.com/the-hcma/bunnify/commit/30471a25cc23b3e6d9c4c6d535dcc44a08097924))
* **agents:** say merge-stack takes the top PR of a stack and forbid a hand-run gh stack merge ([#587](https://github.com/the-hcma/bunnify/issues/587)) ([586ae6a](https://github.com/the-hcma/bunnify/commit/586ae6a48b90fffd9be176661d3eb004bd44d9ca))

## [1.1.2](https://github.com/the-hcma/bunnify/compare/bunnify-v1.1.1...bunnify-v1.1.2) (2026-10-11)


### Bug Fixes

* **spotty-bunny:** only suggest upgrades when one is possible; show commit timestamps ([#572](https://github.com/the-hcma/bunnify/issues/572)) ([dad0887](https://github.com/the-hcma/bunnify/commit/dad0887558ac29d39b07d0a859146c59519a50ed))

## [1.1.1](https://github.com/the-hcma/bunnify/compare/bunnify-v1.1.0...bunnify-v1.1.1) (2026-10-02)


### Bug Fixes

* **spotty-bunny:** count event taps macOS keeps disabling instead of reporting ok ([#560](https://github.com/the-hcma/bunnify/issues/560)) ([b6d7ca5](https://github.com/the-hcma/bunnify/commit/b6d7ca5f89dd60bed9d810f01a2c60bd28fe6a7c))
* **spotty-bunny:** probe grants via launchd and guide through each pane ([#559](https://github.com/the-hcma/bunnify/issues/559)) ([9e18494](https://github.com/the-hcma/bunnify/commit/9e1849493c3c1bb435ef2a8c69f9e8274fe9ea27))

## [1.1.0](https://github.com/the-hcma/bunnify/compare/bunnify-v1.0.0...bunnify-v1.1.0) (2026-10-01)


### Features

* **spotty-bunny:** add bunnify doctor for stale Input Monitoring grants ([#554](https://github.com/the-hcma/bunnify/issues/554)) ([909d208](https://github.com/the-hcma/bunnify/commit/909d208a1ea74bb21b1c223c361dece7ddb5ea33))


### Documentation

* refresh local github-api-throttle summary to match canonical ([#546](https://github.com/the-hcma/bunnify/issues/546)) ([61538ce](https://github.com/the-hcma/bunnify/commit/61538ce582fcd1cc193b74d9167f40404e97d393))
* sync agent rule template fixes from repository-helpers ([#551](https://github.com/the-hcma/bunnify/issues/551)) ([9d67f40](https://github.com/the-hcma/bunnify/commit/9d67f40fd7cb7fca04ae1ebff97d6341a27ff589))
* sync unwrapped agent rule templates from repository-helpers ([#549](https://github.com/the-hcma/bunnify/issues/549)) ([dcaff87](https://github.com/the-hcma/bunnify/commit/dcaff87292ddbf37818aee0b72e2ba27778c3026))

## [1.0.0](https://github.com/the-hcma/bunnify/compare/bunnify-v0.15.0...bunnify-v1.0.0) (2026-09-21)


### Features

* give the Windows overlay the macOS panel's look ([#486](https://github.com/the-hcma/bunnify/issues/486)) ([b016240](https://github.com/the-hcma/bunnify/commit/b01624092116277f0c7a1791fb3f3c6930e14643))
* open About when the Windows overlay's bunny logo is clicked ([#504](https://github.com/the-hcma/bunnify/issues/504)) ([0076095](https://github.com/the-hcma/bunnify/commit/0076095386cc976b12ced930cb209e747c1445df))


### Bug Fixes

* describe a git-based pipx install as one, not as the PyPI release ([#517](https://github.com/the-hcma/bunnify/issues/517)) ([d540899](https://github.com/the-hcma/bunnify/commit/d5408994203982b88eb39b92577e2b095fccf615))
* describe Spotty Bunny for the platform in `spotty-bunny --help` and drop checkout scripts from `bunnify --help` ([#531](https://github.com/the-hcma/bunnify/issues/531)) ([6bc9b00](https://github.com/the-hcma/bunnify/commit/6bc9b007930074b1b41cd394e6f7de03a82981ee))
* do not report a stopped overlay's last tap health in status ([#530](https://github.com/the-hcma/bunnify/issues/530)) ([53e120e](https://github.com/the-hcma/bunnify/commit/53e120e4c69b53ccb165480046d49fc234152093))
* find the pipx app and venv by their Windows names ([#516](https://github.com/the-hcma/bunnify/issues/516)) ([d6ecf45](https://github.com/the-hcma/bunnify/commit/d6ecf450947001d137c80cf5ec73e08a58dd3fd7))
* ignore a health snapshot from before the running overlay started ([#539](https://github.com/the-hcma/bunnify/issues/539)) ([b029378](https://github.com/the-hcma/bunnify/commit/b0293785c8f5da5c4688729ed08441ceed2f7899))
* keep the Windows overlay usable when the foreground lock refuses focus ([#484](https://github.com/the-hcma/bunnify/issues/484)) ([2f5ca97](https://github.com/the-hcma/bunnify/commit/2f5ca9722dac9ecff0fbffb6d6198ab5894c315d))
* leave the caret at the end after Tab completion and history ([#542](https://github.com/the-hcma/bunnify/issues/542)) ([2f0163b](https://github.com/the-hcma/bunnify/commit/2f0163bd79aee1e8c55fbf81230dd6e6b6575fc5))
* let Upgrade and Install from the overlay's own menu hand off to a new instance ([#532](https://github.com/the-hcma/bunnify/issues/532)) ([398c76a](https://github.com/the-hcma/bunnify/commit/398c76a21a68a43710b33692e23c3af5519c0aec))
* make the help and onboard Spotty Bunny guidance work for Windows ([#519](https://github.com/the-hcma/bunnify/issues/519)) ([b9da86b](https://github.com/the-hcma/bunnify/commit/b9da86bf1c2778bf330d9b2c747055f6faa7ef64))
* paint the Windows About window with one uniform background ([#521](https://github.com/the-hcma/bunnify/issues/521)) ([e3d0176](https://github.com/the-hcma/bunnify/commit/e3d0176adcdada55668035e06a6a89bcb401a431))
* print the onboard install summary once ([#528](https://github.com/the-hcma/bunnify/issues/528)) ([15b859c](https://github.com/the-hcma/bunnify/commit/15b859c64ea1c4212a44a0753934dab99706c663))
* recognize the Windows overlay by command line, not image name ([#505](https://github.com/the-hcma/bunnify/issues/505)) ([80ee7df](https://github.com/the-hcma/bunnify/commit/80ee7df74cc96e0e06f488f2bf5b0781857cf14e))
* record the overlay's own tap health at startup ([#536](https://github.com/the-hcma/bunnify/issues/536)) ([4d1703f](https://github.com/the-hcma/bunnify/commit/4d1703f322a9c135d75583c5ef98df3a810e3ce3))
* report the commit of a pipx install from git instead of unknown ([#515](https://github.com/the-hcma/bunnify/issues/515)) ([0166a3e](https://github.com/the-hcma/bunnify/commit/0166a3e1ad13219b985a687216b970055bd64a75))
* run the managed bunnify-server on Windows ([#537](https://github.com/the-hcma/bunnify/issues/537)) ([3ef1f75](https://github.com/the-hcma/bunnify/commit/3ef1f754f0a776e8efe4ef2ec9167b9942d1b929))
* scope the Spotty Bunny Scheduled Task to the current user ([#481](https://github.com/the-hcma/bunnify/issues/481)) ([690d333](https://github.com/the-hcma/bunnify/commit/690d33388ac28a7e022ada1a5b2fe1e6344be6b9))
* show the action menu when the Windows overlay's bunny is right-clicked ([#520](https://github.com/the-hcma/bunnify/issues/520)) ([747ac3c](https://github.com/the-hcma/bunnify/commit/747ac3c176a213ea0e9fcb3eb1837cdff4cabd58))
* start the Windows overlay timers through user32 instead of win32gui ([#483](https://github.com/the-hcma/bunnify/issues/483)) ([01853ec](https://github.com/the-hcma/bunnify/commit/01853ece48634b01b8ea672269f18cdf56008db6))
* stop the running overlay before install/upgrade re-runs the task ([#518](https://github.com/the-hcma/bunnify/issues/518)) ([8c01ca2](https://github.com/the-hcma/bunnify/commit/8c01ca2cb4aa0b80f7046d86ab840d96e17894de))
* stop the Windows icon code destroying its own device context ([#482](https://github.com/the-hcma/bunnify/issues/482)) ([dd4032e](https://github.com/the-hcma/bunnify/commit/dd4032e4149e441357ed00597a3856616472cfaa))


### Documentation

* add a Windows section to CONTRIBUTING ([#506](https://github.com/the-hcma/bunnify/issues/506)) ([0142e9e](https://github.com/the-hcma/bunnify/commit/0142e9ee214863482758b268e67c8e1e930a45bc))

## [0.15.0](https://github.com/the-hcma/bunnify/compare/bunnify-v0.14.0...bunnify-v0.15.0) (2026-09-19)


### Features

* add windows extra and CLI foundation for Spotty Bunny ([#425](https://github.com/the-hcma/bunnify/issues/425)) ([#430](https://github.com/the-hcma/bunnify/issues/430)) ([217446c](https://github.com/the-hcma/bunnify/commit/217446c6ba46d3564a795878aa8dfc665d4b6e7b))
* bunnify upgrade refreshes the Windows Scheduled Task too ([#467](https://github.com/the-hcma/bunnify/issues/467)) ([#470](https://github.com/the-hcma/bunnify/issues/470)) ([97740f7](https://github.com/the-hcma/bunnify/commit/97740f767fc0f5173cbc978b69f1272b0791b022))
* offer to install Spotty Bunny during setup, on both platforms ([#467](https://github.com/the-hcma/bunnify/issues/467)) ([#469](https://github.com/the-hcma/bunnify/issues/469)) ([667a87c](https://github.com/the-hcma/bunnify/commit/667a87cb8426219cf1babf632e5af02c782b65f9))
* Windows global hotkey capture via WH_KEYBOARD_LL ([#424](https://github.com/the-hcma/bunnify/issues/424)) ([#432](https://github.com/the-hcma/bunnify/issues/432)) ([983e32f](https://github.com/the-hcma/bunnify/commit/983e32fa6f216454fcdc845c101ac069448bf7ef))
* Windows Spotty Bunny About panel ([#428](https://github.com/the-hcma/bunnify/issues/428)) ([#440](https://github.com/the-hcma/bunnify/issues/440)) ([4dbcff0](https://github.com/the-hcma/bunnify/commit/4dbcff0a3a4923d86588061cf499030196c7d080))
* Windows Spotty Bunny overlay polish ([#437](https://github.com/the-hcma/bunnify/issues/437)) ([#463](https://github.com/the-hcma/bunnify/issues/463)) ([6404eac](https://github.com/the-hcma/bunnify/commit/6404eace59580e49bb02a9744f5609c0dc5e637e))
* Windows Spotty Bunny startup update-status ([#436](https://github.com/the-hcma/bunnify/issues/436)) ([#462](https://github.com/the-hcma/bunnify/issues/462)) ([ce85ed8](https://github.com/the-hcma/bunnify/commit/ce85ed8da5f9d567a83f9df6a952af20a8e53834))
* Windows tray icon + overlay search window ([#426](https://github.com/the-hcma/bunnify/issues/426)) ([#435](https://github.com/the-hcma/bunnify/issues/435)) ([980d9b2](https://github.com/the-hcma/bunnify/commit/980d9b298144b7c227047ef508d6ce974c1e0311))


### Bug Fixes

* fall back to a plain label if SysLink is unavailable ([#441](https://github.com/the-hcma/bunnify/issues/441)) ([#466](https://github.com/the-hcma/bunnify/issues/466)) ([705338a](https://github.com/the-hcma/bunnify/commit/705338a80a0cdcb634fc9e2ad296e3928610457e))
* platform-neutral skew/version wording ([#467](https://github.com/the-hcma/bunnify/issues/467)) ([#468](https://github.com/the-hcma/bunnify/issues/468)) ([2cf3bb4](https://github.com/the-hcma/bunnify/commit/2cf3bb4eb763c5990c2819d11f4e32e541d5e449))
* preserve last-known-good LaunchAgent plist on failed restore ([#422](https://github.com/the-hcma/bunnify/issues/422)) ([63136e2](https://github.com/the-hcma/bunnify/commit/63136e2c8aadd7c8703fd67a70881e7b9eee9df3))
* stop stale local server when switching setup mode to remote ([#421](https://github.com/the-hcma/bunnify/issues/421)) ([2cb543c](https://github.com/the-hcma/bunnify/commit/2cb543c4ee573d153ab2e6c400f186c05a332461))
* Windows test-suite compatibility across 5 modules ([#431](https://github.com/the-hcma/bunnify/issues/431)) ([#434](https://github.com/the-hcma/bunnify/issues/434)) ([a31a05a](https://github.com/the-hcma/bunnify/commit/a31a05aa7132dda35b1334bdbe2689bef8515906))


### Documentation

* Windows Spotty Bunny install docs + permissions note ([#429](https://github.com/the-hcma/bunnify/issues/429)) ([#442](https://github.com/the-hcma/bunnify/issues/442)) ([ac12f9f](https://github.com/the-hcma/bunnify/commit/ac12f9f6813b3bf86caefd9bb2993430b97f55f7))

## [0.14.0](https://github.com/the-hcma/bunnify/compare/bunnify-v0.13.1...bunnify-v0.14.0) (2026-09-15)


### Features

* harden LaunchAgent upgrade rollback and add `bunnify status` ([#419](https://github.com/the-hcma/bunnify/issues/419)) ([a2b1334](https://github.com/the-hcma/bunnify/commit/a2b13341dae8212aa68d64ce97459911f41b8033))
* make the spotty-bunny hotkey configurable and migrate config to TOML ([#415](https://github.com/the-hcma/bunnify/issues/415)) ([72806ad](https://github.com/the-hcma/bunnify/commit/72806ad3402103e4225d80aa35342daae5ebb6c6))

## [0.13.1](https://github.com/the-hcma/bunnify/compare/bunnify-v0.13.0...bunnify-v0.13.1) (2026-09-12)


### Bug Fixes

* **spotty-bunny:** reflect self-staleness in the update badge, not just PyPI ([#411](https://github.com/the-hcma/bunnify/issues/411)) ([1e9a80e](https://github.com/the-hcma/bunnify/commit/1e9a80e0dbfdb379d796dce4c12f90634995c96e))

## [0.13.0](https://github.com/the-hcma/bunnify/compare/bunnify-v0.12.1...bunnify-v0.13.0) (2026-09-12)


### Features

* **cli:** emit shell completion via `bunnify --completion <shell>` ([#406](https://github.com/the-hcma/bunnify/issues/406)) ([a0be6d5](https://github.com/the-hcma/bunnify/commit/a0be6d51b0d516090cdd4351666c9f2c73083ba2))


### Documentation

* hyperlink the GitHub handle in the README license notice ([#407](https://github.com/the-hcma/bunnify/issues/407)) ([949a652](https://github.com/the-hcma/bunnify/commit/949a652015329933b27de08230e847939b0e84ee))
* **rules:** adopt dedicated github-api-throttle rule (repository-helpers[#608](https://github.com/the-hcma/bunnify/issues/608)) ([#402](https://github.com/the-hcma/bunnify/issues/402)) ([5ca58cc](https://github.com/the-hcma/bunnify/commit/5ca58cce44344418816e7bf5acb145930bb1b593))

## [0.12.1](https://github.com/the-hcma/bunnify/compare/bunnify-v0.12.0...bunnify-v0.12.1) (2026-09-01)


### Bug Fixes

* import NSWorkspaceDidWakeNotification from Cocoa ([#390](https://github.com/the-hcma/bunnify/issues/390)) ([6e81466](https://github.com/the-hcma/bunnify/commit/6e814668fdceb713596678aa0784ef413ab3d87f))

## [0.12.0](https://github.com/the-hcma/bunnify/compare/bunnify-v0.11.3...bunnify-v0.12.0) (2026-09-01)


### Features

* auto-heal Spotty Bunny stale event taps ([#388](https://github.com/the-hcma/bunnify/issues/388)) ([5ea1da3](https://github.com/the-hcma/bunnify/commit/5ea1da3027f5e46f66c0f8782f5791ddaed40ce9))

## [0.11.3](https://github.com/the-hcma/bunnify/compare/bunnify-v0.11.2...bunnify-v0.11.3) (2026-08-30)


### Bug Fixes

* confirm configured server mode before setup/upgrade changes ([#384](https://github.com/the-hcma/bunnify/issues/384)) ([506b30d](https://github.com/the-hcma/bunnify/commit/506b30d75743ac94992df78290a759c928fe36a7))

## [0.11.2](https://github.com/the-hcma/bunnify/compare/bunnify-v0.11.1...bunnify-v0.11.2) (2026-08-27)


### Bug Fixes

* qualify the About panel server build-skew warning by mode ([#378](https://github.com/the-hcma/bunnify/issues/378)) ([cf3e3ad](https://github.com/the-hcma/bunnify/commit/cf3e3adb3e292d85fa14d8ccdf3b25718b1eeb89))

## [0.11.1](https://github.com/the-hcma/bunnify/compare/bunnify-v0.11.0...bunnify-v0.11.1) (2026-08-27)


### Bug Fixes

* reliably identify Bunnify's own processes (LaunchAgent detection + build marker) ([#369](https://github.com/the-hcma/bunnify/issues/369)) ([85ae6a2](https://github.com/the-hcma/bunnify/commit/85ae6a2a437cad5e45c1a822a544e94927291d8d))

## [0.11.0](https://github.com/the-hcma/bunnify/compare/bunnify-v0.10.0...bunnify-v0.11.0) (2026-08-26)


### Features

* unified version coherence for local and remote installs ([#366](https://github.com/the-hcma/bunnify/issues/366)) ([9063b3f](https://github.com/the-hcma/bunnify/commit/9063b3f6bebbccc29088649c27276f766f222c36))

## [0.10.0](https://github.com/the-hcma/bunnify/compare/bunnify-v0.9.2...bunnify-v0.10.0) (2026-08-26)


### Features

* LaunchAgent for local server; confirm unreachable remote ([#360](https://github.com/the-hcma/bunnify/issues/360)) ([a6f46da](https://github.com/the-hcma/bunnify/commit/a6f46daedacb5151588362e1f7def01d0cd45190))


### Bug Fixes

* ignore GITHUB_SHA in installed-wheel packaging smoke ([#364](https://github.com/the-hcma/bunnify/issues/364)) ([4a279d0](https://github.com/the-hcma/bunnify/commit/4a279d06de3bf70c23489ce90d721c46ebcc21f0))


### Documentation

* align README and quick reference with server LaunchAgent ([#363](https://github.com/the-hcma/bunnify/issues/363)) ([5dabcc0](https://github.com/the-hcma/bunnify/commit/5dabcc044554a98b0193f6a58910e4207ccf46cd))

## [0.9.2](https://github.com/the-hcma/bunnify/compare/bunnify-v0.9.1...bunnify-v0.9.2) (2026-08-25)


### Bug Fixes

* retry GitHub token for Spotty Bunny Tab completion ([#357](https://github.com/the-hcma/bunnify/issues/357)) ([c2f31c5](https://github.com/the-hcma/bunnify/commit/c2f31c5c320882eb15598fd0bd7a7ac3d1794edf))

## [0.9.1](https://github.com/the-hcma/bunnify/compare/bunnify-v0.9.0...bunnify-v0.9.1) (2026-08-22)


### Bug Fixes

* refresh onboard summary after Spotty Bunny install ([#351](https://github.com/the-hcma/bunnify/issues/351)) ([1254d6f](https://github.com/the-hcma/bunnify/commit/1254d6f005f6f734db3a6ca133450e289297785b))
* Spotty Bunny Home/End and empty-Tab browse ([#352](https://github.com/the-hcma/bunnify/issues/352)) ([d1de57a](https://github.com/the-hcma/bunnify/commit/d1de57aeee8b992285738176be5488cbb88bdd5a))

## [0.9.0](https://github.com/the-hcma/bunnify/compare/bunnify-v0.8.3...bunnify-v0.9.0) (2026-08-22)


### Features

* seamless macOS onboard and Spotty Bunny install flow ([#348](https://github.com/the-hcma/bunnify/issues/348)) ([55fb2c9](https://github.com/the-hcma/bunnify/commit/55fb2c92ac05553ac9c46f82e98e11a48ae22222))


### Bug Fixes

* decouple onboard upgrade test from release version bumps ([#350](https://github.com/the-hcma/bunnify/issues/350)) ([bd8f51e](https://github.com/the-hcma/bunnify/commit/bd8f51e11eb7185c3617a1d5fa570f3aef8f5a97))

## [0.8.3](https://github.com/the-hcma/bunnify/compare/bunnify-v0.8.2...bunnify-v0.8.3) (2026-08-21)


### Bug Fixes

* keep example bookmarks path in sdist for uv build ([#342](https://github.com/the-hcma/bunnify/issues/342)) ([bab2286](https://github.com/the-hcma/bunnify/commit/bab2286536571afb1c135764508578231eccc881))

## [0.8.2](https://github.com/the-hcma/bunnify/compare/bunnify-v0.8.1...bunnify-v0.8.2) (2026-08-21)


### Bug Fixes

* restore Spotty Bunny clipboard and page navigation ([#338](https://github.com/the-hcma/bunnify/issues/338)) ([664e63a](https://github.com/the-hcma/bunnify/commit/664e63a474602e5729e1c48a587c960dfa3dbffc))

## [0.8.1](https://github.com/the-hcma/bunnify/compare/bunnify-v0.8.0...bunnify-v0.8.1) (2026-08-20)


### Bug Fixes

* restore Spotty Bunny Tab completion and Google fallback ([#336](https://github.com/the-hcma/bunnify/issues/336)) ([b69539c](https://github.com/the-hcma/bunnify/commit/b69539c0e081f5e8027fcaf7c23ab07fa9b01deb))

## [0.8.0](https://github.com/the-hcma/bunnify/compare/bunnify-v0.7.1...bunnify-v0.8.0) (2026-08-20)


### Features

* declare bookmark placeholder completion kinds in JSON ([#328](https://github.com/the-hcma/bunnify/issues/328)) ([6bf90db](https://github.com/the-hcma/bunnify/commit/6bf90dbda4b04ba7a7e8cdce738bb8131350fa64))
* extend bookmark examples with GitHub complete markers ([#329](https://github.com/the-hcma/bunnify/issues/329)) ([ace673f](https://github.com/the-hcma/bunnify/commit/ace673f7b1720ee38b55fd798a7b47fa257ad5af))


### Bug Fixes

* harden spotty-bunny LaunchAgent install and TCC handling ([#330](https://github.com/the-hcma/bunnify/issues/330)) ([aa5d766](https://github.com/the-hcma/bunnify/commit/aa5d76615ff0b1cf80e26881c52a1be72b198c98))
* tighten About panel links for repository and version ([#326](https://github.com/the-hcma/bunnify/issues/326)) ([0f1b8ba](https://github.com/the-hcma/bunnify/commit/0f1b8baf7d65ed39cd7f639dc7f453304b870e92))

## [0.7.1](https://github.com/the-hcma/bunnify/compare/bunnify-v0.7.0...bunnify-v0.7.1) (2026-08-19)


### Bug Fixes

* Spotty Bunny pipx install flow, About layout, and shared logo ([#323](https://github.com/the-hcma/bunnify/issues/323)) ([68fb2ff](https://github.com/the-hcma/bunnify/commit/68fb2ff2769be8387e064c314a0c3af622abed2d))

## [0.7.0](https://github.com/the-hcma/bunnify/compare/bunnify-v0.6.1...bunnify-v0.7.0) (2026-08-18)


### Features

* add macOS dual-Control no-op overlay ([#308](https://github.com/the-hcma/bunnify/issues/308)) ([b8c6cb3](https://github.com/the-hcma/bunnify/commit/b8c6cb33f2a9c02f1dacd6d55a7e6225af52e75c))
* install Spotty Bunny as a login LaunchAgent ([#320](https://github.com/the-hcma/bunnify/issues/320)) ([b7fe2b9](https://github.com/the-hcma/bunnify/commit/b7fe2b904adf182b6d4054bfeae2b7f34f82db61))
* polish Spotty Bunny UI and REPL auto-start ([#316](https://github.com/the-hcma/bunnify/issues/316)) ([753cedf](https://github.com/the-hcma/bunnify/commit/753cedf4d34086beb2cf661af02443fbf290b675))
* resolve Spotty Bunny Enter and open URLs ([#306](https://github.com/the-hcma/bunnify/issues/306)) ([#315](https://github.com/the-hcma/bunnify/issues/315)) ([18205be](https://github.com/the-hcma/bunnify/commit/18205be6b660353548f3240dafc9f15596d780e9))
* reuse Spotty Bunny and server, and add Install to the logo menu ([#322](https://github.com/the-hcma/bunnify/issues/322)) ([25ea51c](https://github.com/the-hcma/bunnify/commit/25ea51c1112737a02ed58be40c45866ff3d0a373))
* share CLI REPL history with Spotty Bunny ([#304](https://github.com/the-hcma/bunnify/issues/304)) ([#311](https://github.com/the-hcma/bunnify/issues/311)) ([bfd3cfc](https://github.com/the-hcma/bunnify/commit/bfd3cfc95890ecb3b2903f2d7259bd2f3bf7648a))
* Spotty Bunny about links, logo menu, and update check ([#321](https://github.com/the-hcma/bunnify/issues/321)) ([349e57c](https://github.com/the-hcma/bunnify/commit/349e57cf59ca52637380cf00d27ba837ac3a748e))
* Tab-complete Spotty Bunny with CLI completers ([#305](https://github.com/the-hcma/bunnify/issues/305)) ([#312](https://github.com/the-hcma/bunnify/issues/312)) ([512a1f4](https://github.com/the-hcma/bunnify/commit/512a1f47ece4dbe636d6ffe6ef9eb0aa11c643ac))


### Bug Fixes

* **deps:** batch updates including CVE fixes ([#318](https://github.com/the-hcma/bunnify/issues/318)) ([26b5e4b](https://github.com/the-hcma/bunnify/commit/26b5e4b24cabfb51b9367f028a5ec8bfec95467d))
* restore Spotty Bunny typing, Esc dismiss, and overlay chrome ([#319](https://github.com/the-hcma/bunnify/issues/319)) ([98a4ef1](https://github.com/the-hcma/bunnify/commit/98a4ef1328fa6c14d85ac081f934b76e4f4ab6d6))
* Spotty Bunny Ctrl-C, dual-Control chord, logging, and rename ([#310](https://github.com/the-hcma/bunnify/issues/310)) ([5625205](https://github.com/the-hcma/bunnify/commit/56252053ebdc44efee462bd652c11ec7221a12cb))
* Spotty Bunny primary display, logo, and about panel ([#317](https://github.com/the-hcma/bunnify/issues/317)) ([d6effe4](https://github.com/the-hcma/bunnify/commit/d6effe48790bf8986f8cb889ccaacbdf51401e27))

## [0.6.1](https://github.com/the-hcma/bunnify/compare/bunnify-v0.6.0...bunnify-v0.6.1) (2026-08-13)


### Bug Fixes

* match REPL Tab completions as contiguous substrings ([#295](https://github.com/the-hcma/bunnify/issues/295)) ([c5d812a](https://github.com/the-hcma/bunnify/commit/c5d812a74441c14e0ef39928459d20c28fa04fbe))

## [0.6.0](https://github.com/the-hcma/bunnify/compare/bunnify-v0.5.0...bunnify-v0.6.0) (2026-08-13)


### Features

* add bunnify stop for the managed local server ([#290](https://github.com/the-hcma/bunnify/issues/290)) ([95ca0c2](https://github.com/the-hcma/bunnify/commit/95ca0c21988fd6147cc4a7e8e0fbbfa73eb465c2))
* compare upgrade from/to builds and replace older local servers ([#292](https://github.com/the-hcma/bunnify/issues/292)) ([95c84a8](https://github.com/the-hcma/bunnify/commit/95c84a8061c74fd0583f22ba2f0911ddea81bb52))
* show build identity on setup, REPL, and pipx upgrade ([#289](https://github.com/the-hcma/bunnify/issues/289)) ([a9c6923](https://github.com/the-hcma/bunnify/commit/a9c6923475d0297dc4c739607dbf5a4337e23734))

## [0.5.0](https://github.com/the-hcma/bunnify/compare/bunnify-v0.4.0...bunnify-v0.5.0) (2026-08-13)


### Features

* seed example bookmarks during setup and refresh docs ([#284](https://github.com/the-hcma/bunnify/issues/284)) ([36e08b0](https://github.com/the-hcma/bunnify/commit/36e08b0e8488d3c763360227186cd840bc39ce94))


### Bug Fixes

* wait for port free after managed server stop ([#282](https://github.com/the-hcma/bunnify/issues/282)) ([22a1b69](https://github.com/the-hcma/bunnify/commit/22a1b6958b6ef6a5222f6258cd27f8202bd79927))

## [0.4.0](https://github.com/the-hcma/bunnify/compare/bunnify-v0.3.0...bunnify-v0.4.0) (2026-08-12)


### Features

* embed release commit and clarify busy-port setup ([#280](https://github.com/the-hcma/bunnify/issues/280)) ([83f279e](https://github.com/the-hcma/bunnify/commit/83f279eeff5c3b976815893296b224b3c7e1a606))

## [0.3.0](https://github.com/the-hcma/bunnify/compare/bunnify-v0.2.0...bunnify-v0.3.0) (2026-08-12)


### Features

* bunnify onboard + PyPI next-step docs ([#277](https://github.com/the-hcma/bunnify/issues/277)) ([dca2a1f](https://github.com/the-hcma/bunnify/commit/dca2a1fbac6a46208e9dcf05e471bc1460b2d991))
* web UI version under logo + Edge/bunnylol welcome ([#279](https://github.com/the-hcma/bunnify/issues/279)) ([dfd2fc1](https://github.com/the-hcma/bunnify/commit/dfd2fc1f58082b188f6cbe4c3024eea069cf8fd5))

## [0.2.0](https://github.com/the-hcma/bunnify/compare/bunnify-v0.1.1...bunnify-v0.2.0) (2026-08-12)


### Features

* local/remote setup with health verification ([#264](https://github.com/the-hcma/bunnify/issues/264)) ([#267](https://github.com/the-hcma/bunnify/issues/267)) ([4789548](https://github.com/the-hcma/bunnify/commit/47895483faf141fd8de1d93ba56caf589c12e55d))
* pipx-ready bunnify-server and packaging smoke ([#263](https://github.com/the-hcma/bunnify/issues/263)) ([#268](https://github.com/the-hcma/bunnify/issues/268)) ([85ea7df](https://github.com/the-hcma/bunnify/commit/85ea7df91a605dc0ef18fe39e19ec7de03e507df))
* XDG config for bookmarks and settings ([#261](https://github.com/the-hcma/bunnify/issues/261)) ([#266](https://github.com/the-hcma/bunnify/issues/266)) ([1f8fce6](https://github.com/the-hcma/bunnify/commit/1f8fce637900fbb1d37841d44a115064ba4fe3b9))


### Bug Fixes

* restore systemd startup after pipx packaging ([#271](https://github.com/the-hcma/bunnify/issues/271)) ([5e25c00](https://github.com/the-hcma/bunnify/commit/5e25c00db9cf9b39ea5380631cd8fda37a062d22))
* use @.name.value jsonpath so Release Please bumps uv.lock ([#270](https://github.com/the-hcma/bunnify/issues/270)) ([5239ef6](https://github.com/the-hcma/bunnify/commit/5239ef6f34877a41c58b37b82fd69dab3aa95e87))


### Documentation

* modernize install and usage for pipx and XDG ([#265](https://github.com/the-hcma/bunnify/issues/265)) ([#272](https://github.com/the-hcma/bunnify/issues/272)) ([c613b63](https://github.com/the-hcma/bunnify/commit/c613b631911725431d93959431e79935d5161982))
