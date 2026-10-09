# C4D iOS Streaming Integration Plan

> Status updated 2026-10-08: this is the original architecture plan. The feature branch has a self-contained macOS arm64/C4D 2026 candidate. Build 29 passes all 47 selected desk-phone checks on C4D 2026.4 and the selected iPhone 13 Pro/iOS 18.7.8, including continuous AR with joystick, scene playback and recording, one packaged native image and clean shutdown. Real ARKit positioning remains deferred at the user’s request. Video defaults to and caps at 30 fps. Complete document updates are retained for live motion in every timeline state, at up to ten Hz during video; the packaged SDK handler owns stream events and the test timer only observes results. [Ordinary benchmark 59](test-results/c4d-performance-59/summary.json) passes two-minute AR/joystick motion at 29.983 presented fps and completes ten-minute recording at 29.972 presented fps, with 18,066 keyed frames. All measured phases have zero decoder/presentation freezes and clean shutdown. The complete practical benchmark remains failed: one brief group of fresh-image windows reaches 26.135/s, below the unchanged 27/s floor. The package is accepted for functional progress with an explicit nonblocking pacing warning, following the user’s request; full performance qualification remains unqualified. Physical hand motion and complex-scene/thermal limits remain separate checks. The normal installation remains build 20 until the user saves the open scene and closes C4D. The package uses Blender 3.0.28’s exact latest helper and filtered native color. The bundled iOS companion patch applies cleanly to the latest checkout, producing stream/driver files identical to the fixed receiver. Practical pacing acceptance warns on brief jitter while preserving failures for visible pauses and stale images. See [the parity matrix](docs/ios-stream-parity.md), [performance report](docs/ios-stream-performance.md), [ExecPlan](docs/ios-stream-performance-execplan.md) and [verification report](docs/ios-stream-verification.md).

## Objective

Integrate the same real-time stream workflow used by Omniscient Blender with Omniscient iOS into the Cinema 4D plugin, while reusing the existing helper transport stack where possible.

Primary target:
- iOS remote control + live viewport stream against Cinema 4D.
- Protocol compatibility with the current iOS Blender remote flow.

## Source References

- C4D plugin repo (implementation target):
  - `/Users/raphael/Documents/GitHub/Omniscient/omniscient-cinema4d`
- Helper WebRTC stack (reuse target):
  - `/Users/raphael/Documents/GitHub/Omniscient/omniscient-helper/src/webrtc_client`
- iOS stream and remote contract (compat target):
  - `/Users/raphael/Documents/GitHub/Omniscient/omniscient-ios/Omniscient/src/ui/stream`
  - `/Users/raphael/Documents/GitHub/Omniscient/omniscient-ios/Omniscient/src/tools/streaming`

## Original Starting State

- `omniscient-cinema4d` is importer-centric today and has no stream runtime.
- `omniscient-helper` already handles signaling, WebRTC channels, control channel reliability, and shared memory ingestion.
- iOS already expects a Blender-remote-compatible control/state protocol over WebRTC data channels.

## Scope

In scope:
- Add a C4D stream runtime in the plugin.
- Reuse helper for WebRTC/signaling/channel transport.
- Implement iOS control message handling in C4D.
- Stream C4D viewport frames to iOS through helper.
- Keep parity with core Blender remote features (camera motion, timeline control, playback state, reconnect behavior).

Out of scope (phase 1):
- iOS UI redesign.
- Replacing helper WebRTC implementation.
- Non-iOS consumers.
- Advanced depth features if C4D depth extraction is unstable (defer behind feature flag).

## Architecture Decision

Decision: reuse `omniscient-helper` as a sidecar process and implement a C4D adapter layer.

Why:
- Preserves proven WebRTC/signaling behavior.
- Avoids duplicating transport logic inside C4D Python.
- Keeps iOS contract stable.
- Reduces risk and implementation time by focusing C4D work on control application + viewport capture.

## Proposed C4D Runtime Components

Create a new package under `Omniscient/lib/stream/`:

- `session_manager.py`
  - Owns stream lifecycle (start/stop/reconnect/retry state machine).
- `helper_process.py`
  - Launches, monitors, and stops helper sidecar.
  - Configures environment variables and command args.
- `helper_control_client.py`
  - Talks to helper control socket (`start`, `stop`, `pause`, `resume`, `configure`, `status`, `ping`).
- `control_router.py`
  - Parses control payloads from helper and dispatches C4D actions.
- `c4d_actions.py`
  - Applies camera/timeline/settings changes on C4D main thread safely.
- `viewport_capture.py`
  - Captures C4D viewport frames and writes shared memory frames for helper.
- `state_publisher.py`
  - Sends DCC state updates back (timeline state, focal length, latency, clock sync).
- `diagnostics.py`
  - Structured stream logs and health snapshots.

Integration points:
- Register stream commands/UI entry inside `Omniscient/Omniscient.pyp`.
- Reuse existing scene/camera helpers where applicable from `Omniscient/lib/`.

## Protocol Parity Targets

Implement and validate at minimum:

Incoming (iOS -> C4D):
- `cam_motion`
- `cam_fps`
- `timeline` (`set_frame`, play/pause/step)
- `viewport_mode`
- `config` (resolution/aspect ratio/fps targets)
- `focal_length`
- `camera_record`
- `playerReady`
- `clock_sync_ping`

Outgoing (C4D -> iOS):
- `timeline_state`
- `focal_length`
- `clock_sync_pong`
- `latency_report` (if available)
- `reconnect_request` (on session continuity events)

Channel parity:
- `control` channel reliable.
- `camera` channel low-latency lossy.
- `depth` channel optional for phase 1.

## Milestones

### M0: Contract and Runtime Design (1 day)

Deliverables:
- Final message mapping doc (iOS <-> C4D).
- C4D stream module skeleton and lifecycle interfaces.
- Helper process contract for C4D (env + IPC).

Exit criteria:
- All required control/state message types mapped.
- No unresolved API ambiguity for initial implementation.

### M1: Control-Only End-to-End (2-3 days)

Deliverables:
- Start/stop stream session from C4D.
- Pairing flow through helper signaling.
- Control channel ingest and C4D action dispatch (no video yet).
- Timeline/camera/focal control parity baseline.

Exit criteria:
- iOS can connect and control C4D camera + timeline reliably.
- Reconnect and pause/resume path validated manually.

### M2: Viewport Video Streaming (2-4 days)

Deliverables:
- Viewport frame capture pipeline.
- Shared memory producer feeding helper.
- iOS live viewport rendering from C4D stream.
- Dynamic runtime config updates (resolution/fps).

Exit criteria:
- Stable live video at target FPS on representative scene.
- No UI freeze on C4D main thread during capture.

### M3: Session Robustness and Telemetry (1-2 days)

Deliverables:
- Connection health checks and restart behavior.
- Grace periods + debounced state transitions.
- Diagnostic logging and latency/clock metrics.

Exit criteria:
- Graceful recovery from helper crash/network loss.
- Actionable logs for support/debug.

### M4: Optional Depth Channel (2-5 days, gated)

Deliverables:
- Depth extraction from C4D viewport/render path.
- Shared memory depth frames + helper depth channel forwarding.
- Feature flag and fallback path.

Exit criteria:
- Depth stream usable and synchronized with camera frames.
- If quality/perf insufficient, feature remains off by default.

## Implementation Sequence

1. Add stream package scaffold and command entry in C4D plugin.
2. Implement helper lifecycle + control socket client.
3. Implement control routing and safe main-thread C4D action execution.
4. Add state publishing (timeline/focal/clock).
5. Add viewport capture -> shared memory video path.
6. Harden reconnect/retry/telemetry.
7. Add depth behind feature flag if feasible.

## Testing Strategy

Local checks:
- Unit tests for control message parsing and routing.
- Unit tests for session state machine transitions.
- Serialization round-trip tests for control/state payloads.

Integration checks:
- Pairing success, reconnect success, helper restart recovery.
- Camera motion latency and timeline correctness.
- Play/pause/step correctness against C4D timeline.
- Resolution/FPS reconfiguration while streaming.

Manual acceptance suite:
- Cold start connection.
- Network interruption and resume.
- Scene switch and camera object change while connected.
- Long-running session stability test.

## Acceptance Criteria

- iOS Blender-remote flow works against C4D without iOS-side protocol changes.
- Camera and timeline controls are functionally equivalent to Blender experience.
- Live viewport stream remains stable under expected scene complexity.
- Disconnect/reconnect behavior is predictable and recoverable.
- Logging is sufficient for support triage.

## Risks and Mitigations

- C4D main-thread safety for scene mutations.
  - Mitigation: all scene mutations marshaled through main-thread queue/timer.
- Viewport capture performance variability.
  - Mitigation: adaptive FPS, resolution caps, optional frame skipping.
- Helper assumptions tied to Blender naming.
  - Mitigation: add DCC-agnostic env aliases and document C4D profile.
- Protocol drift between iOS and DCC implementations.
  - Mitigation: maintain shared message schema tests and parity checklist.

## Rollout Plan

1. Internal alpha: control-only with logging enabled.
2. Internal beta: add video path and reconnect hardening.
3. Limited user validation on supported C4D versions.
4. Public release once parity checklist passes.

## Open Questions

- Minimum acceptable FPS/latency targets per supported C4D version?
- Preferred helper packaging strategy for plugin distribution (embedded vs external dependency)?
- Should depth be required for parity, or treated as optional enhancement in first public release?
- Is camera-record behavior expected to match Blender exactly in phase 1?
