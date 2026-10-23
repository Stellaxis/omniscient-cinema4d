# C4D-SUITE — dependency blocker and port design

## Verdict

**Not ported / not validated.** This commit documents a base mismatch; it does not
implement framing, takes, raw recording, re-smoothing, focal editing or UI.
No pure-core or DCC-layer test pass is claimed.

The requested branch `codex/c4d-camera-takes-suite` and local `master` both
started at `d3f31379b169face896856fe7ed1652fb1e73a75` (`feat: bump v1.1.0`).
That tree contains the offline `OmniscientImporter/` plugin only. It has no
`Omniscient/`, live pose receiver, recording controls, camera-control listener,
`STREAM_INTEGRATION_PLAN.md`, `docs/`, or Python test suite (`test/` contains
`video.omni`). `cameraBaker.py` bakes an imported Alembic camera; that is not the
live stream recorder requested here.

The supplied earlier worktrees were inspected read-only:

| Worktree / ref | Observed commit | Available integration surface |
| --- | --- | --- |
| `c4d-control-queue` | `c9f5ee334a10d880b4b7b0d7b119c7f66c28e3fc` | Python stream plugin, control queue, live AR and recording |
| `c4d-fresh-frame` | `565546dada290c83fe59c1a32c16617c3217eac9` | Python stream plugin, native capture design and isolated launch harness |
| `bl-suite` | `1091d0bc7c06794a4136a01bfff327cbd24a91e6` | Reviewed suite source of truth |

`d3f3137` is not an ancestor of `c4d-control-queue`: their merge base is
`954821c823a11c6dc7669878efccc3371bad53c0`. The stream ref has 104 commits not
reachable from the requested base; the endpoint diff is 153 files, 38,982
insertions and 149 deletions. Copying or rebasing that implementation into this
packet would import substantial unrelated work and bypass the explicit
read-only/no-merge constraints. No such import was made.

The prerequisite for implementation is a port branch based on an owner-selected
stream implementation, with the importer changes reconciled there. This report
does not silently choose a release candidate or advance any shared branch.
No native feature requirement has been demonstrated: the needed live hooks on
the stream refs are Python. The blocker is absent dependencies on this base.

## Read-only integration map

The following locations refer specifically to `c4d-control-queue` at `c9f5ee3`,
not files in this branch:

- Listener registration: `Omniscient/lib/stream/runtime.py`,
  `StreamRuntime._register_control_handlers()` and `_dispatch_action()`.
  Routing/normalization: `control_router.py`, `ControlMessageRouter.route()`.
- Main-thread admission: `c4d_actions.py`, `C4DActions.dispatch()`,
  `_submit_coalesced_action()`, `_submit_control_action()`,
  `MainThreadActionQueue`. Existing barriers, generation guards, bounded queue,
  release fencing and duplicate-event admission must survive the port.
- Live AR: `_handle_cam_motion()`; `_handle_cam_pose()` delegates to it.
  Its additive-yaw and view-matrix fallback branches each call `cam.SetMg()`
  before `_record_live_playback_frame()` and optional `_tick_camera_recording()`.
  `_handle_cam_fps()` applies joystick/navigation separately.
- Recording: `_handle_camera_record()`, `_prepare_record_camera()`,
  `_record_live_playback_frame()`, `_flush_record_playback_samples()`,
  `_tick_camera_recording()`, `_insert_camera_record_keyframes()` and
  `_ensure_vector_track()`. Start currently calls `_clear_camera_record_tracks()`;
  managed recording must replace that destructive behavior.
- Live target: `_live_control_scene_camera()` uses the hidden stream scene
  camera in Viewport mode. `_ios_rot_to_c4d()` documents the existing handedness
  conversion; `_doc_units_per_meter()` supplies scene units.

## Pure sources to vendor when the dependency is present

Read `bl-suite/docs/pr/codex-camera-takes-suite.md`, including all review fixes.
The exact pure sources under `OmniscientImporter/stream/` are:

| Source | Responsibility |
| --- | --- |
| `framing.py` | `Pose`, `FramingState`, `apply_framing`, control state machine |
| `take_core.py` | Monotonic take planning; bounded v1/v2 raw archive and capture |
| `take_resmooth_core.py` | Zero-phase smoothing, focal processing, quaternion helpers |
| `take_framing.py` | Framing provenance replay after offline smoothing |

Vendor them under `Omniscient/lib/stream/blender_take_core/`, with a source-commit
header and a manifest of source hashes. Preserve all source bytes after the
header. Do not modify the math. Thin C4D adapters must handle coordinate basis,
units, matrix conversion, tracks, SDK lifetime and scene persistence.
`framing_runtime.py` is a Blender adapter, not one of the pure cores: it imports
Blender logging and constructs `mathutils.Matrix`. Do not copy it as a C4D
runtime. Likewise, the pure `archive_motion()` explicitly reconstructs the
**Blender world basis**; lack of `bpy` does not establish C4D coordinate parity.
C4D raw decoding needs a tested adapter around existing C4D conversion before
calling the unchanged smoothing and replay cores.

No unused vendor tree was added to the importer-only plugin. Copied pure tests
would validate the Blender core without validating the requested C4D port.

## Step 1 — framing design; BLOCKED

Use one shared framing boundary for both accepted AR pose branches after
existing stabilization/navigation and before `SetMg`/recording. With no active
mapping/locks, pending commands or managed recording, bypass the boundary,
locks, pose allocations and matrix conversion entirely. Compare disabled
sequences bit-for-bit with the selected C4D stream base, including origin
changes. No added sample delay or buffering is permitted.

Convert C4D matrices into the pure core's canonical world-up/camera basis and
back in an adapter. Test identity, yaw/pitch/roll, vertical poles, units,
translation, engagement snapshots and recenter feedback. Keep the unframed
integration/filter state separate from the displayed framed position so the
mapping is not accumulated twice. Never substitute Blender's live filter for
C4D's current HPB/delta filter.

Register the four phone `framing.*` messages explicitly. Handle their dotted
names through an explicit dispatch map rather than Python method-name lookup.
Coalesce the latest actual boolean for each of `horizon_lock`, `height_lock`,
`tripod` in a separate bounded three-field state; ignore all other fields.
Keep at most 64 ordered actions, drop the oldest on overflow with a warning,
and drain coalesced state before actions at the next accepted pose. Preserve
existing queue fences and session resets. A saturation test must retain a final
`tripod=False` and Go Home. Local controls use the same intent queue.

Set Home resolves the current C4D modeling axis/pivot on the main thread, stores
its actual location and heading as internal `framing.home`, and applies it at
the next accepted sample. Missing pivot context must report unavailable rather
than invent Home. Minimal panel controls: three default-OFF toggles, Recenter,
Set Home from Pivot and Go Home; expose pending toggle/Home state.

Required validation remains unrun: copied pure tests plus C4D stubs exercising
both AR branches, unknown fields, overflow, no-op identity, unit/basis round
trips, session reset, Home ordering and the forbidden-boundary inactive test.

## Step 2 — native take design; BLOCKED

Choose **Cinema 4D Take System overrides**, with per-take transform/lens CTracks
on the native override nodes, rather than a manual track-swap stash on the
stream camera. This fits C4D's scene take hierarchy, animation overrides and
native undo. Maxon's [TakeData API](https://developers.maxon.net/docs/py/2026_0_0/modules/c4d.modules/takesystem/TakeData/index.html)
provides creation, activation, deletion and automatic main-thread undo;
[BaseTake](https://developers.maxon.net/docs/py/2026_0_0/modules/c4d.modules/takesystem/BaseTake/index.html)
provides parameter overrides. Exact animation ownership still needs an SDK
smoke: recording to the scene camera's ordinary tracks is insufficient.

At opt-in, create a managed Original snapshot once, preserving the transform
and lens tracks/values from the current take context. Leave existing Main/user
take animation intact. Create independent managed sibling takes from that
snapshot, with persistent IDs and a non-reused ordinal high-water mark. Never
rename, delete or record into Original via suite commands. Existing managed
cameras keep producing distinct takes even when the creation toggle is off.
Refuse unsupported constrained/parented camera histories before allocating
recording tracks; do not silently bake destructive replacements.

All scene mutations run on C4D's main thread. Group SDK take operations and
metadata changes in document undo blocks; use the Take System's automatic
undo without double-registering it. Rename needs an explicit change undo.
Delete activates a surviving managed take/Original first and refuses Original.
Persist IDs, raw data, replay status and settings in scene-owned containers
linked to the camera and native take, never by display name or external cache
path. Verify container size behavior before choosing raw text versus bounded
scene-owned chunks. Build tracks before attaching/replacing them so allocation
failure preserves the previous take. Include automatic stop/timeline-end paths.

Required tests remain unrun: independent recordings, Original track digest,
activate/rename/delete undo, duplicate names, multiple cameras, document switch,
existing user Take context, allocation rollback and save/reload persistence.
No claim is made about undo or native track ownership from stub tests alone.

## Step 3 — raw, smoothing and focal design; BLOCKED

Capture detached validated wire payloads and the C4D recording snapshot; capture
framing state/events at accepted sample timestamps, never receiver-tail time.
Keep raw immutable. Sticky replay refusal must cover applied joystick/native
navigation, mode changes and origin changes throughout recording; returning to
Free or smoothing strength zero cannot clear it. Complete raw lens events may
still support focal-only edits when motion replay is refused.

Stop is transactional: flush keyed motion, detach capture and pack before
attaching persistent archive storage. In `finally`, end recording, restore
animation/playback ownership and clear pending recorder state even if packing
or attachment fails. Preserve keyed animation, mark Raw unavailable and warn
once on incomplete capture. All offline entry points reject unavailable raw
before allocating replacement tracks. Apply smoothing always starts from raw,
then replays framing, then writes replacement tracks in one undoable operation;
independent focal editing likewise starts from raw.

Retain the unchanged Blender limits: 100,000 samples, 64 MiB serialized wire,
16 KiB/sample; framing 100,000 events / 8 MiB; decoded and compressed archive
128 MiB each; encoded text 176 MiB. Hitting a capture cap disables raw capture
without breaking keyed recording or Stop. Enforce reader caps before processing,
including bounded zlib output. Version 1 bypasses framing replay; version 2
stores initial state and ordered resolved Home/control events. Engagement
snapshots during replay come from the newly smoothed pose through the preceding
mapping. Record-start unframed position must be stored separately.

Required tests remain unrun: copied archive/smoothing/framing suites, malformed
and nonfinite wire, corruption/bomb/caps, injected packing/storage failures,
sticky navigation refusal at zero strength, focal-only allowance, repeated raw
processing, horizon replay and scene save/reload.

## Viewport behavior

Preserve the frozen C4D behavior: accepted Camera-mode AR controls move the
hidden scene camera even when Viewport capture displays the editor view.
Horizon lock constrains that camera's roll; height lock constrains its world
height; tripod fixes its translation and removes roll. Recenter and Go Home
change that camera's mapping, and Set Home resolves the scene pivot. None of
these controls should move the displayed editor perspective view solely because
capture is in Viewport mode. This is the proposed port behavior based on the
existing target selection, not a new product decision or tested implementation.
Blender likewise targets its hidden scene camera in frozen Viewport behavior;
Maya targets the displayed persp view. The cross-DCC decision remains open.

## Validation and headless availability

Base inventory commands and exits are preserved under
`output/c4d-suite/{base-evidence,dependency-checks}.json` (ignored local artifacts).
Each of the following returns **128**, proving the missing integration dependency:

```sh
git cat-file -e HEAD:Omniscient/lib/stream/c4d_actions.py
git cat-file -e HEAD:Omniscient/lib/stream/runtime.py
git cat-file -e HEAD:Omniscient/lib/stream/control_router.py
git cat-file -e HEAD:STREAM_INTEGRATION_PLAN.md
```

C4D 2026 `c4dpy.app` is installed; the specified 2027 app is absent. An SDK-only
availability probe was attempted through `~/.claude/heavy-slot.sh nice -n 10`,
with `HEAVY_SLOTS=2`, `g_prefspath`, module search paths, script path and temporary
files isolated under this worktree's `output/c4d-suite/`. Built-in core modules
were read from the application directory. No installed plugins or owner prefs
were modified, copied or repaired. The probe is not an integrated feature smoke.
The [Maxon preference-path documentation](https://help.maxon.net/c4d/en-us/Content/html/11083.html)
and [c4dpy manual](https://developers.maxon.net/docs/py/2026_0_0/manuals/manual_py_c4dpy.html)
explain the isolation argument and first-run licence requirement.

The exact expanded command, environment, elapsed time, exit and outcome are in
`output/c4d-suite/sdk-probe.json`; stdout is `sdk-probe.log`.

Step 4 verdict: **UNAVAILABLE / NOT VALIDATED**. The probe produced no SDK output
within the 45-second post-slot startup window and was terminated; child exit
**143**, runner exit **0** (the runner records failures rather than treating them
as a smoke pass). No licence prompt was observed, so this is recorded as a
startup timeout, not as a confirmed licence failure. No licence repair or
credential operation was attempted. No integrated C4D feature smoke was possible
on the supplied base, irrespective of interpreter availability.

Step 5 verdict: documentation-only handoff. `git diff --check` passed (exit 0).
No unit tests were run: no executable plugin or test code changed. Runtime,
preferences, installed plugins, native binaries and phone were untouched; no
push or merge was performed. All three implementation stages remain blocked on
the stream-base prerequisite, not passed or completed.
