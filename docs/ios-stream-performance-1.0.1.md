# Retained C4D 1.0.1 performance baseline — 2026-10-07

This historical report qualifies only archive `e50f0548…`. Current C4D 1.0.2 work is in [the performance report](ios-stream-performance.md) and [ExecPlan](ios-stream-performance-execplan.md).

**Retained 1.0.1 performance baseline:** An explicit 30 fps configuration sustains about 30 fps while idle and during scripted camera movement, but drops to 27.70 fps while recording, with a slowest five-second window of 25.63 fps and a 150 ms phone presentation gap. The package's usual 60 fps policy has ample average throughput, but produces a 233 ms presentation freeze during recording. The earlier 3/3 functional acceptance result remains valid for its 19 checks; those checks do not certify sustained frame pacing.

Both measured runs use the unchanged final archive `e50f05486ffa53d5db9de80073d7b1216ac38b2a4e5afd8f81021408ae02ed2a`, C4D 2026.4 on the Apple M4 Max/macOS 27.0 host, and the selected `iPhone 13` (iPhone 13 Pro, iOS 18.7.8). The receiver is the same signed Omniscient Diagnostics 3.1.16 (247) executable qualified previously: `d1211ecded405bf71baa6075f4f7697c64808607f8b2f6adefe845df381aaf60`. Its [build evidence](../output/ios-receiver-current/ios-build.json) records the source used to build it; these observations do not qualify later iOS source revisions. Package bytes and normal C4D preferences were not changed.

## Actual phone presentation rates

The scene contains three cubes at 1280×720, H.264 configured at 4 Mbps, with native color capture and no depth. Each run warms up for 20 seconds. Movement sends approximately two bounded camera commands per second; recording uses playback and an adaptive timeline range. Frame rates below come from increasing frame counters, including unique frames presented through the production Metal renderer, rather than the requested FPS setting.

| FPS policy | Phase | Measured duration | C4D frames written/s | Phone presented/s | Lowest five-second phone rate | New presentation freezes |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| Explicit 30 fps | Idle | 180.23 s | 30.00 | 29.98 | 28.55 | 0 |
| Explicit 30 fps | Movement | 60.04 s | 29.98 | 30.01 | 28.59 | 0 |
| Explicit 30 fps | Recording | 60.18 s | 28.15 | **27.70** | **25.63** | 0 |
| Usual 60 fps policy | Idle | 60.20 s | 53.04 | 50.86 | 47.61 | 0 |
| Usual 60 fps policy | Movement | 30.19 s | 39.02 | 38.06 | 32.70 | 0 |
| Usual 60 fps policy | Recording | 30.22 s | 45.80 | 44.34 | 32.68 | **1** |

The 30 fps run's longest phone presentation gap is 66.67 ms before recording and 150.01 ms during recording. Its idle phase also has one logged sender window with a 61.92 ms p95 interval, above the declared 50 ms pacing limit. Movement passes all declared criteria. Recording fails the average and five-second frame-rate criteria and the sender/presentation gap criteria; its worst sender gap is 155.93 ms. Zero counted freezes in this run does not mean every 33.3 ms frame deadline was met.

At the usual 60 fps policy, the longest presentation gap grows from 66.67 ms during idle to 116.68 ms during movement and 233.35 ms during recording. Recording increments both the Metal presentation and WebRTC decoder freeze counters once, with a worst logged sender gap of 226.74 ms. Its average rate remains above 30 fps; that average hides the visible interruption. Failing the benchmark's 60 fps rate thresholds alone would not prove inadequate 30 fps capacity, but the recorded freeze independently fails smooth playback.

Presentation gap maxima are cumulative from connection and include setup/warmup. Phase frame rates and freeze deltas exclude warmup. Five-second rates include the timing and quantization of diagnostic observations; they are not individual frame deadlines. Sender p95/max figures cover the cadence windows emitted by the helper's existing logger, rather than a separately captured trace of every sender interval.

## Where to investigate next

The 30 fps recording slowdown is already present in C4D's frame-write rate, before transport and phone decoding. Native capture itself has a worst rolling p95 of 2.07 ms during that phase, while the helper drops ten additional frames. The 60 fps run drops 125 helper frames during idle, 44 during movement and 43 during recording. Neither run reports viewport capture errors, shared-memory write errors or busy-slot drops, and both keep 1280×720 throughout.

This points investigation toward C4D main-thread scheduling during playback/key creation, timeline/key metadata work, and helper queue/frame pacing. That is an inference from counters and timings, not a measured attribution to a specific function. A next performance change should include an instrumentation-light comparison and rerun these phone phases, followed by functional acceptance of its new archive. The retained 1.0.1 runtime enforces a 60 fps minimum; the explicit 30 fps run uses its existing `OMNISCIENT_C4D_TARGET_FPS_FLOOR=30` override as well as its target-FPS override.

## Evidence and repetition

See the [repeatable benchmark guide](../scripts/performance/README.md), [benchmark tool](../scripts/performance/run_phone_performance.py) and [aggregate measurements](../test-results/c4d-performance-qualification.json). Two measured runs completed; neither passes every declared criterion. Both acknowledge owned shutdown and report no cleanup errors. Their frame/freeze counters remain monotonic, and retained benchmark source hashes match the reports.

- [Attempt 01](../test-results/c4d-performance-01/summary.json): test instrumentation called the capture-stats property as a function. No performance phases ran; the shutdown observation also failed. This failed attempt remains retained.
- [Attempt 02](../test-results/c4d-performance-02/summary.json): five measured minutes at explicit 30 fps; [phase metrics](../test-results/c4d-performance-02/performance-phases.json), [samples](../test-results/c4d-performance-02/performance-samples.jsonl) and exact benchmark source retained.
- [Attempt 03](../test-results/c4d-performance-03/summary.json): two measured minutes at the usual 60 fps policy; [phase metrics](../test-results/c4d-performance-03/performance-phases.json), [samples](../test-results/c4d-performance-03/performance-samples.jsonl), exact benchmark and instrumented worker retained.

This is a small scene on one host/phone using test-worker observations and phone stats polling. It does not qualify complex production scenes, continuous AR tracking, long-take thermal behavior, other networks/hardware or performance parity with Blender-private.
