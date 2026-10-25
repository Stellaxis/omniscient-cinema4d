# C4D dev consolidation — 2026-10-25

The requested sources are consolidated on local branch `dev` in
`/Users/raphael/Dev/omni-worktrees/omniscient-cinema4d/c4d-dev`.
All source tips are ancestors, all source test files are retained, and a local
1.1.0 stream package was built and audited. The all-passing pytest requirement
is blocked by five failures already present at the build-47 baseline; the
consolidation introduces no additional failing test IDs. No pre-existing test
or runtime behavior was changed to mask those failures.

## Sources and merge sequence

Created the new worktree and branch from
`6aefb5c2e37200f84ad8ed6733bbbaff596b1646` (`fix/advertised-ip-blender-rule`).
Then performed these merges in the requested order, each with `--no-ff`:

| Source | Merge commit | Result |
| --- | --- | --- |
| `fix/control-wake-on-receive` | `02690d3` | Clean; includes `a9f67c8` and `e827994` |
| `master` | `2174d95` | Two predicted conflicts, resolved below |
| `codex/c4d-camera-takes-suite` | `fd485d1` | Clean; design document only |

Copied the main checkout's untracked diagnosis into
`docs/c4d-joystick-latency-diagnosis.md` and committed it as `f10859f`.
The copy retains all 175 lines and changes only 127 occurrences of
`/Users/raphael/Documents/GitHub/Omniscient/` to
`/Users/raphael/Dev/Omniscient/`. The original file remains untracked and unchanged;
its SHA-256 is
`828e4d880a6d1cbd4ac36a2be00216919acf4f8fff2c0d9eee57b79f9b1c8200`.

All 12 source-tip ancestry checks (`git merge-base --is-ancestor <tip> dev`)
passed:

| Source branch | Verified tip |
| --- | --- |
| `fix/advertised-ip-blender-rule` | `6aefb5c2e37200f84ad8ed6733bbbaff596b1646` |
| `c4d-blender-parity` | `d42414b6d486077445003a0b011dcddcaba86bb2` |
| `c4d-fresh-frame` | `565546dada290c83fe59c1a32c16617c3217eac9` |
| `c4d-relisten-parity` | `3c84370ec4d00cff082ea86067b026e09d706c3d` |
| `c4d-control-queue` | `c9f5ee334a10d880b4b7b0d7b119c7f66c28e3fc` |
| `c4d-latency-parity` | `cbef5f2bfcc29ef29b1cce854e7f3e4e7782467c` |
| `fix/candidate-helper` | `cbef5f2bfcc29ef29b1cce854e7f3e4e7782467c` |
| `fix/keep-c4d-bugreports` | `a75ec780bcc382d2bdb366cbd1153d7a6e8a8f16` |
| `feat/c4d-ios-stream-integration` | `ecdfd4f810b22f786c02500e632b1aaaf1abb648` |
| `fix/control-wake-on-receive` | `e827994392d295cdbed479f1c338cce7509a1088` |
| `master` | `d3f31379b169face896856fe7ed1652fb1e73a75` |
| `codex/c4d-camera-takes-suite` | `b34583a7cb7559fd7157228db7274e7eb89c7884` |

## Conflicts and version alignment

- `.gitignore`: retained the union of both sides. Build 47 already included
  every nonblank master rule, including `output/`, so the resolved file is
  byte-identical to the build-47 file. All native, output and test-result ignore
  rules remain present.
- `Omniscient/lib/plugin_version.py`: resolved the rename-aware conflict using
  master's exact contents (master stores it at
  `OmniscientImporter/lib/plugin_version.py`). `PLUGIN_INFO['version']` changes
  from `1.0.2` to the released `1.1.0`.

No other tracked version-string edits were required by tests or packaging.
Master's merged `CHANGELOG.md` supplies its existing 1.1.0 release entry and EOF
newline. Historical build-script archive names and documentation remain as
recorded. The generated package's filename and manifest `plugin_version` use
1.1.0; no release tag, candidate-number increment or further version bump was
made.

## Verification

Read `README.md`, `STREAM_INTEGRATION_PLAN.md`, `package.py`,
`scripts/package_build43.py`, and the b46/b47 packaging commits before execution.
Both full pytest runs used the requested interpreter and Maya checkout:

```sh
PYTHONDONTWRITEBYTECODE=1 \
OMNISCIENT_TEST_MAYA_ROOT=/Users/raphael/Dev/Omniscient/omniscient-maya \
nice -n 10 /Users/raphael/miniforge3/bin/python3 -m pytest -q test
```

| Revision | Passed | Failed | Skipped | Total | Duration |
| --- | ---: | ---: | ---: | ---: | ---: |
| Baseline `6aefb5c` before any merge | 453 | 5 | 1 | 459 | 52.27 s |
| Consolidated source `f10859f` | 461 | 5 | 1 | 467 | 50.93 s |

All eight added control-wake cases passed. The final commit adds this report
only; tested runtime, tests and package inputs are unchanged.

The identical five baseline/final failures are:

1. `test/test_stream_m1.py::RuntimeReceiverMitigationTests::test_reset_health_tracking_starts_a_new_webrtc_connection_episode`:
   `_HelperControl` test double lacks `stream_generation`.
2. `test/test_stream_m3.py::ReadyAndGoodbyeSessionInstanceTests::test_poll_ready_state_preconnect_ready_false_recovers_after_grace`:
   readiness lambda rejects the `timeout_s` keyword.
3. `test/test_stream_m3.py::ReadyAndGoodbyeSessionInstanceTests::test_poll_ready_state_triggers_recovery_on_session_instance_change`:
   readiness lambda rejects the `timeout_s` keyword.
4. `test/test_stream_recovery_parity.py::test_local_start_ack_does_not_reset_three_retry_budget`:
   an expected successful `_request_session_recovery('helper_connect_failed')`
   returns false.
5. `test/test_stream_review_regressions.py::test_connected_channels_with_broken_media_cannot_renew_retry_budget`:
   mocked recovery thread starts once; the assertion expects three starts.

The skipped case is the optional current-helper broker check in
`BundledSignalingTests`: the worktree has no sibling
`omniscient-helper/scripts/signaling_server.py`. Its declared skip reason is
`Current helper broker unavailable in this checkout`.

The next best step for an all-passing suite is a separately scoped repair of
these existing test failures: update the helper/readiness doubles to the
current interfaces, then investigate the two retry simulations against the
current recovery policy before deciding whether tests or production behavior
need correction. The packet excludes unrelated fixes, so no such repair was
included in this consolidation.

Other checks passed:

- The union of every source branch's test files is present: 32 of 32 paths,
  including Python tests, C++ fixtures and `test/video.omni`; zero missing.
- `git diff --check` and `git diff --check 6aefb5c dev`.
- `py_compile` of all four touched Python files:
  `Omniscient/lib/plugin_version.py`, `Omniscient/lib/stream/runtime.py`,
  `scripts/latency/build_c4d_b46.py`, and `test/test_stream_control_wake.py`.
  Explicit compiled outputs were written under this worktree's ignored
  `output/dev-consolidation-20261025/py_compile/` directory.
- All original source branch tips remain unchanged. `master`, `origin/master`
  and `origin/dev` remain at `d3f31379b169face896856fe7ed1652fb1e73a75`.
  The main checkout remains on `c4d-latency-parity` with the original untracked
  diagnosis. Existing worktrees were not changed or removed.

Evidence is retained under `output/dev-consolidation-20261025/` in this
worktree: `pytest-baseline.log`, `pytest-final.log`, `source-checks.json`, and
`package-build.log`.

## Local package

Built without GUI, network, helper execution, native rebuild, signing or
installation, at nice level 10. A local builder under the ignored evidence
folder follows b46/b47's byte-checked ZIP overlay method and calls
`package.audit_archive` and `package.audit_macho`. It overlays the consolidated
`runtime.py` and `plugin_version.py` onto the existing audited b47 archive,
updates manifest hashes/version/source identity, and preserves all other ZIP
members and their metadata. It requires clean tracked source and verifies
coverage of all non-generated plugin source files.

`package.py` itself unconditionally invokes the native SDK build and has no
prebuilt-native option; its default Xcode 16.4/26.6 directories are absent.
The historical b46/b47 scripts pin old sources/paths. The local overlay avoids
changing those tracked scripts and reuses the existing b47 native/helper bytes
with their original provenance, as the later build scripts do.

- Package:
  `/Users/raphael/Dev/omni-worktrees/omniscient-cinema4d/c4d-dev/output/dev-consolidation-20261025/package/Omniscient_c4d_v1.1.0-macos-arm64-stream.zip`
- SHA-256:
  `5ccca9517463f048cb30ff8afb4e1638caaade715d0183b2d21370e4307fc3b7`
- Source revision: `f10859f0a96319e9ffc9450fb9e7dc9fd29ece4a` (clean).
  The later report-only commit does not change packaged inputs.
- Input archive:
  `/Users/raphael/Dev/Omniscient/omniscient-cinema4d/output/performance-release-47/Omniscient_c4d_v1.0.2-macos-arm64-stream.zip`
- Input SHA-256:
  `30bb85587ca8bcdd242750d22975bdb646163c8444a2d0cecbbc2cbfe8b096b0`
- Exactly three changed archive members: `Omniscient/lib/plugin_version.py`,
  `Omniscient/lib/stream/runtime.py`, `Omniscient/runtime/manifest.json`.
- Archive/manifest checksum and ZIP integrity audits passed. Extracted helper
  and native bridge pass strict signature verification, arm64-only architecture
  and dependency audits; required native exported symbols are present.
- Helper 0.2.2 and native bridge remain byte-identical to b47. The helper retains
  its Apple Development signature. No helper or native image was executed.
- Builder: `output/dev-consolidation-20261025/build_consolidated_package.py`.
  Package evidence: `output/dev-consolidation-20261025/package/package-build.json`
  and `SHA256SUMS`.

## Change accounting and remaining risks

Beyond the conflict resolutions and diagnosis copy, source merges bring
`Omniscient/lib/stream/runtime.py`, `test/test_stream_control_wake.py`,
`scripts/latency/build_c4d_b46.py`, `CHANGELOG.md`, and
`docs/pr/codex-c4d-camera-takes-suite.md`. This report is the only additional
tracked file. The local builder, logs, compiled checks, verified binary copies
and package are ignored output artifacts confined to the new worktree. There
are no additional tracked code/test fixes, refactors or feature changes.

The full-suite pass remains blocked by the five pre-existing failures above.
The b46 control-wake behavior and b47 helper 0.2.2 have never been validated
together on device. Headless tests and archive audits do not establish camera,
phone, timing, reconnect, joystick-latency or long-running performance acceptance.
No C4D GUI, phone, helper, simulator, device run, GitHub Actions, web research,
push, tag or installation was performed.

The archive inherits b47's deliberately pinned native source digest
`ecf5ac4a397700206999f1a78cb4bbe451a39da96d4cd088c5b8065e0ab2cd0f`, based on
`27683b8fb3884d52f3ebe82712f0385e32a8d21d` plus its recorded startup-default
delta. It is not a rebuild of the branch's later native experiments (whose
source digest is `97b50f073c1f60f6e4a6157a92770ba782d48298b778eaadf5d962fe05d24b3f`).
Those native provenance fields are preserved rather than claiming fresh binary
coverage of all branch native source. The takes-suite remains a design and
dependency-blocker document; no takes-suite feature was implemented.
