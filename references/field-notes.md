# Field notes: observation versus reusable rule

The source project was a fixed-eye AIUI music toy built and tested in November 2026. These findings explain design choices; they are not warranties for later firmware or every immersive product.

| Observed failure or decision | Reusable lesson |
| --- | --- |
| Long-hold logic waited for an Enter hold, but real touch emitted wakeup keyword `assistant` | Trace the physical host path; keep gesture mappings adaptable |
| Head pitch changed menu selection/scroll | Make menu input ownership exclusive; skip gaze and omit head-selectable targets |
| Pitch-clamped recenter left the virtual scene offset on a bench-mounted device | Full-pose and gravity-preserving recenter are different contracts |
| A “desk” appeared as an inclined card | Model constant-height world geometry and derive downward viewing angle |
| Dense per-face clipping/transforms reduced native Canvas frame rate | Measure draw cost; a panorama approximation can be a justified target-specific fallback |
| Runtime notes accumulated too many audio sources | Bound voice/node lifetime; test cancellation and teardown under long runs |
| Smaller JS image ownership counters coexisted with growing native memory | Measure native residency; bounded decode reuse may be better than repeated eviction when disposal is ineffective |
| Cold decode yields remained on every cache hit | Keep real decode cooperative, but remove unnecessary event-loop trips from native-work-free hits |
| App audio counters stayed clean while the sink starved | Track same native audio-track underrun deltas and consumed frames, not only scheduler counters |
| First `onCanplay` fired below the native startup buffer threshold | Wait for actual appended PCM; pair readiness with a measured prefill watermark |
| A Worker could exchange messages but lacked native audio support | Keep supported player ownership in the Page; move only pure synthesis to the Worker |
| Larger prefill improved continuity but delayed musical edits | Measure the queue/latency tradeoff and tune per product; 600ms is not a universal default |
| Offline audio and video used different notions of pause/dwell time | Share a deterministic action timeline and actual audio-derived frame clock |
| A pause/clear action looked correct but the MP4 had no audio stream | Verify encoded streams and audible content before uploading |
| Both sync and async storage returned `lock() not supported` | Test persistence on target; degrade honestly to session-only state |
| Moving-head screenshots looked tilted | Record pose context before “correcting” camera framing |
| Black pixels were baked outside a rounded store icon | Preserve alpha and inspect against the uploader's actual background |
| Saving icon metadata repacked cloud version from 1.0.1 to 1.0.2 | Track cloud/source/store versions separately and preserve prior archives |
| Historical README contradicted newer measured behavior | Date observations and identify superseded decisions |
| Progressive JPEG (`SOF2`) backdrops, indexed PNG-8 + `tRNS` monochrome-green sprites, and `pyftsubset` `.otf` pixel fonts decoded with zero errors on Ink `0.21.0` monochrome Glasses 2 hardware (cutting a ~6.56 MiB 4-scene `.aix` to ~1.67 MiB with zero resizing) | Meet the `<= 2 MiB` `.aix` budget with 100% native formats (JPEG + PNG-8 + subsetted `.otf`) instead of unverified codecs like WebP, AVIF, or WOFF2 |
| `aix-cli` only hard-skips `.aix/` when walking a source directory, sweeping `.DS_Store`, backups, and logs into `.aix` | Always include a scoped `.aixignore` at the agent source root and audit actual `.aix` archive entries |
| Baked opaque panoramas carried spurious `A=254` pixels from float interpolation, keeping them as 32-bit RGBA PNG | Flatten near-opaque alpha noise to RGB before opaque JPEG encoding and verify PSNR against the source |
| Exported transparent sprite frames retained nonzero RGB values under `A=0` pixels, inflating PNG streams | Zero RGB under `A=0` before palette quantization or lossless `oxipng` compression |
| An icon build step emitted both a Base64 JS module and standalone raw `.png` files inside the source root | Keep only one runtime icon representation inside the upload root so `.aix` does not duplicate bytes |

## What this release actually verifies

This repository's starter and helpers have automated math/input/media checks and an official AIX static check recorded in the repository verification note. That does not establish wearer comfort, physical touch mapping or device performance for this new generic starter. The originating application supplied physical long-hold feedback, IMU logs and observed frame-rate samples; those do not transfer to a new build automatically.

The initial skill release had only draft evidence. A later Studio observation showed the source application's older store version live and a newer optimized debug upload saved; those remain separate states. The generic starter has not been published or device-certified. Detailed sanitized optimization evidence and its limits are in [Native performance](native-performance.md).

## Sources and refresh points

- [AIUI docs](https://open.rokid.com/aiui): framework/API contracts; inspect current target types if docs are inaccessible.
- [AIUI Studio](https://aiui.rokid.com/): live package, upload and review state.
- [Fusion Pixel Font](https://github.com/TakWolf/fusion-pixel-font): font variants, provenance and OFL license.
- [FFmpeg documentation](https://ffmpeg.org/ffmpeg.html) and [ffprobe documentation](https://ffmpeg.org/ffprobe.html): installed encoding/inspection options.
- The installed official `@yodaos-pkg/aix-cli --help`: exact command signatures.

The reference numbers (viewport, focal length, coverage, dwell delay, node count, menu row count) are named examples. Tune them to the next product and validate the visible result.
