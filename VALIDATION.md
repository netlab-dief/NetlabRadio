# Validation performed

## Scenario RAM accounting correction — December 14, 2026

- Reproduced the reported RAM error with 10 periodic CAM vehicles at 94 Hz,
  one RSU at 100 Hz and one bus at 10 Hz, duration 10 s, encoding 2 (6 Mbit/s).
  The old fixed 32 KiB/frame reservation rejected that workload at 512 MiB.
- Replaced it with actual IQ/PSDU lengths plus a 4 KiB/frame allowance for both
  record copies and queue/index overhead. The same workload prepares 10,500
  frames without drops, with 169.7 MiB IQ and a 224.4 MiB total reservation.
- GUI and CLI now accept a scenario RAM budget of 64..8192 MiB (default 512).
  Preparation, archive loading, upload size limits and repeat-start validation
  use the same setting. Errors include the current minimum requirement and
  component breakdown. Budget changes do not alter waveform identity.
- Full suite: **115 tests passed**. Regression tests cover the reported 10 s
  workload, budget validation, active-run rejection, start after lowering the
  budget and the HTTP setting. No RF transmission was performed.

## Optional scenario save/load — December 14, 2026

- Full suite: **110 tests passed**. Added archive roundtrips through real files,
  identical IQ/schedule/identifier and report restoration, including overload,
  step workloads, empty scenarios, fractional durations and PCAP replay without
  the original trace. Import is tested with the encoder and generation disabled.
- Rejected malformed versions/formats, corrupted/truncated/extra data, invalid
  FCS/IQ, overlapping/missing/duplicate schedule entries and duration/frame/RAM
  limit violations. Failed imports preserve the existing scenario; active runs
  refuse file operations. Imported amplitude is preserved across modem settings.
- HTTP tests cover authenticated upload, download headers, restoration and
  repeated byte-identical download. Existing RAM-only preparation tests pass.
- Browser demo: loaded a saved 0.2 s scenario at amplitude 0.1 into an app using
  the default amplitude, verified restored ID/duration and enabled Save, and
  downloaded it. The download matched the original file byte for byte. No
  browser console errors. No RF transmission was performed.

## Repeatable IQ in RAM — December 14, 2026

- Sample-index planning and repeated frozen IQ verified without file I/O;
  decoded frames match the planned PSDUs, including across streaming blocks.
- Deterministic overload/drop handling, RAM/frame/log limits, cancellation,
  template isolation and repeat sessions covered by automated tests.
- Simulated UHD C API verifies the device-clock timestamp, continuous samples,
  first SOB/last EOB, final ACK, error invalidation and cleanup fault latch.
- Real modem TX worker with a fake radio verifies repeated identical IQ,
  exclusion of UDP traffic and refusal of concurrent radio edits. HTTP tests
  cover offline preparation and invalidation.
- Browser demo: prepared a 10 s scenario (332 frames, 28.8 MiB reservation),
  verified ready state and invalidation warning after a seed edit. No browser
  console errors. Both scripts parse and DOM references resolve.
- Full suite: **97 tests passed**, including coding-reference and UHD ABI checks.
  **No RF transmission was performed for this update.** Sample-relative timing,
  sustained streaming and analog reproducibility must still be measured on a
  B200 with an independent receiver in an attenuated RF setup.

## Traffic generator transmits for real; simulation removed — December 14, 2026

- The offline simulation is gone: no EDCA simulator, batch/real-time modes,
  synthetic spectrum or `--traffic-sim`/`--traffic-out`/`--traffic-trace`/
  `--traffic-duration`. Starting the generator transmits the stations'
  traffic through the B200 under the existing safeguards; step and ramp
  workloads are now allowed during transmission.
- Full regression suite: **80 tests passed** (52 existing plus 28 in
  `tests/test_traffic.py`), three consecutive runs. `--self-test` passes.
- Encoder speed-up: `scramble()` and `convolutional()` in
  `ieee80211p_native.py` were vectorized with NumPy (they were per-bit Python
  loops). Output is bit-identical to the previous functions on 400 random
  inputs (0..5000 bits, all seeds); `encode()` of a 282-byte PSDU went from
  1.7 ms to 0.38 ms. The trigger: with the old encoder, in a session with
  short idle gaps between bursts, each encode took 3–7 ms (macOS lowers the
  CPU clock between bursts), which limited the generator to about 190
  bursts/s in the test with a simulated radio.
- Queue: waiting frames leave in AC order then generation order; frames
  older than the maximum wait expire; queue limit enforced; generated =
  transmitted + dropped after the session.
- Simulated UHD radio through the real `run()` TX thread: frames sent at
  generation time (delay < 50 ms with a 1 ms radio; 392/392 sent at 300
  frames/s with a mean delay of 2.7 ms); bursts decode to the logged PSDUs;
  `transmitted.pcap` matches the transmitted frames in transmit order; with a
  20 ms radio, AC_VO is fully served while AC_BK accumulates delay; a step
  workload changes the transmitted rate (≈100 then ≈300 frames/s); refusals
  for gain, `rx` mode, demo, `--traffic-no-hw-tx`, wrong acknowledgement and
  duration; gain raised during a session, the frame cap and stopping the
  radio all end the session.
- tshark 4.6.8 on frames generated without a radio (27 stations, 20 s):
  2184 frames, no malformed packets or warnings, all FCS good, 1396 CAMs, 694
  with a low-frequency container.
- GUI: both scripts parse in JavaScriptCore, every element id referenced
  exists, no duplicates. **The tab was not inspected in a browser and no
  session with the real B200 was run for this update.**

## IEEE 802.11p Traffic Generator — December 10, 2026

*Superseded by the December 14 entry: the offline simulation, EDCA model and
`--traffic-sim` described here were removed.*

- Full regression suite: **82 tests passed** (52 existing, unchanged, plus 30
  in `tests/test_traffic.py`), three consecutive runs, launcher environment
  with Numba. `--self-test` still passes.
- Airtime model equals the sample length of `encode()` for all eight rates and
  28..1530-byte PSDUs; generated CAM and generic frames decode bit-exactly with
  the existing `Receiver` (FCS valid).
- Wireshark/tshark 4.6.8: a 20 s scenario with 27 stations (vehicles, RSUs,
  buses, generic 0–1448-byte payloads) produced 2914 frames with no malformed
  packets or warnings, FCS good, 1698 CAMs decoded (716 with a low-frequency
  container, 40 RSU containers). This check found and fixed one encoding
  error before release (an extension bit wrongly added to
  `YawRateConfidence`). A tshark test is included and skipped if tshark is
  absent.
- EDCA invariants under load (120 stations, AC_VO/AC_BE): every non-colliding
  start at least AIFS after the previous busy period, colliding starts within
  8 µs, busy time equal to the union of transmission intervals, conservation
  generated = scheduled + dropped + unsent. AC_VO access delay < AC_BK under
  saturation; immediate access on an idle medium; queue limit enforced.
  Batch and incremental (50 ms steps) advancing give identical schedules.
- Traffic models: periodic 10 Hz ±1 frame over 60 s; Poisson within 5σ;
  ETSI CAM intervals 100..1000 ms in multiples of `T_CheckCamGen`, RSU 1 Hz,
  low-frequency container every 500 ms; step/ramp workload levels and scaled
  rates. A station's generation times are unchanged when other stations are
  added (separate traffic and MAC random streams; the first implementation
  failed this test and was fixed).
- Replay: export → import → replay preserves MSDUs and relative timing;
  speed factor, looping, pcapng with ns-resolution option, Ethernet
  GeoNetworking, skipped non-GN frames.
- Energy-detection occupancy: 30 % duty-cycle test signal measured as 30 %;
  occupancy of the synthetic baseband within 2 points of the simulated busy
  ratio.
- Hardware path with a simulated UHD radio through the real `run()` TX
  thread: bursts transmitted only after arming; refused with
  `--traffic-no-hw-tx`, in demo mode, with wrong acknowledgement, excessive
  duration, non-static workload or `tx_gain` above the limit; raising
  `tx_gain` during a session aborts it; stopping the radio aborts it;
  transmitted bursts decode to the scheduled PSDUs; generator bursts are
  counted separately from UDP `TX`.
- HTTP API on the demo server: configuration validation, real-time and batch
  sessions, synthetic waterfall rows, all exports, trace upload, per-source
  replay counts equal to the original trace, token/origin checks.
- GUI: both scripts parse in JavaScriptCore and every element referenced by
  the new tab exists in the page. **The new tab was not inspected in a
  browser during this update**; check it visually before relying on it.
- **No hardware transmission, on-air test or measurement with a connected
  B200 was performed for this update.** Hardware-session timing, achievable
  burst rate and measured occupancy on real hardware are unvalidated.

## Antenna controls, capture safety and diagnostics — November 30, 2026

- Full regression suite: **48 tests passed**, using the launcher environment
  with Numba. Includes actual runtime capture through a simulated radio: one
  valid and one bad-FCS frame saved, only the valid frame forwarded over UDP.
- RX2/TX-RX selection reaches the UHD antenna setter; TX rejects RX2. Simulated
  live reconfiguration verifies RX stop/restart at receive boundaries.
- Capture tests verify existing bytes are preserved, collision paths differ,
  the header is visible while open, and BADFCS flags/original CRC are retained.
- Browser demo verified selection of TX/RX and the bad-FCS checkbox, application
  without JavaScript console errors, and continued spectrum/waterfall display.
- Local warmed-up Numba benchmarks (minimum of 12 runs) measured about 2.12,
  6.02 and 16.66 ms for 128/500/1500-byte payloads respectively, QPSK 3/4.
  The prior 500-byte case measured 7.77 ms. Benchmarks exclude UHD acquisition
  and GUI symbol callbacks; they are not sustained RF throughput measurements.
- Existing captures independently checked: 95/95 and 11/11 stored frames had
  valid CRCs. The 95-frame capture was at 5910 MHz and contained seven MAC
  sequence-number gaps; their cause cannot be determined from the PCAP alone.
- No new on-air test or equivalence to GNU Radio sensitivity is claimed.


## Manual tuning update — November 26, 2026

- All **43 unittest tests passed** with the current local source tree.
- Custom frequency, sample rate and independent RF filter accepted atomically;
  input limits and nonfinite values rejected.
- Live reconfiguration verified using a simulated radio at 433.92 MHz,
  2.4 MS/s and a requested 1.5 MHz RF filter.
- RF filter setter/readback verified with a fake UHD API, independently of
  sample rate; automatic filter request clamps to the hardware bandwidth range.
- Custom-rate PCAP omits the nonstandard Radiotap legacy bitrate field.
- Browser demo verified: manual MHz/MS/s inputs, custom preset indication,
  applied settings and spectrum/waterfall recentered at 433.920 MHz with
  displayed RF span 432.720..435.120 MHz.
- Arbitrary tuning and bandwidth combinations have not been validated on
  a connected B200 in this update.

## Waterfall update — November 26, 2026

- All **39 unittest tests passed** with the current local source tree.
- Verified narrow-tone frequency placement after FFT-column reduction and
  0.5 dB transport quantization.
- Verified incremental row cursors, retune/reset history clearing, monotonic
  sequence numbers and the bounded 30-second/300-row history.
- Verified the local waterfall API returns only new rows and rejects an
  invalid cursor.
- Browser checked in explicit software demo: live waterfall, fixed RF center,
  five-second display selection, color legend and independent waterfall pause.
- No additional RF validation was performed for this display update.

## Earlier validation

Date: November 24, 2026. ARM64 Mac, Python 3.13, NumPy 2.4.4, UHD 4.11.

The following results were recorded during the original implementation validation:

- 34 unittest tests passed, including the centered spectrum view.
- Software loopback: 32 frames, all eight encodings, 0/37/500/1500-byte payloads,
  two-tap multipath, noise, 22 kHz CFO and 511-sample chunks.
- Consecutive packets with variable-length chunks and positive and negative CFO.
- FCS checking: corrupted frame rejected and the following frame recovered.
- Reset after a discontinuity; noise without packets.
- 32 comparisons of the data encoding chain against `utils.cc` from the supplied
  gr-ieee802-11 C++ sources: encodings 0..7 and 28/127/528/1528-byte PSDUs.
  Standalone compilation of DSP helpers, without GNU Radio.
- ctypes layout checked by compiling a C program against UHD headers: sizes and
  offsets of stream args, stream cmd, tune request and tune result.
- Local libuhd loaded and all 36 C functions used by the application resolved.
- Simulated UHD sends: short-send handling, SOB/EOB, timeout and underflow.
- PCAP opened with tshark: 5860 MHz frequency, 9 Mbit/s data rate, FCS present,
  source/destination MAC addresses and sequence number decoded correctly.
- Python and zsh syntax checked.
- GUI checked in the browser: 64QAM 3/4 selection, STA equalizer, grid,
  480-point plot and Stop button, in explicit simulation mode.
- 32 equalizer/encoding combinations checked in software loopback with CFO and
  multipath; the constellation tap remains active even for frames with an
  incorrect FCS, as in the original carrier connection.
- Atomic control validation, preservation of concurrent edits, 480-point window
  limits, and simulation worker start/stop.
- Local HTTP API: configuration forwarding, rejection of incorrect tokens and
  invalid values.
- Reconfiguration during RX checked with a simulated radio, including
  stop/reset/start and no UHD changes during an ongoing read.
- Known amplitude 0.3+0.4j: RMS/peak 0.5, level −6.0206 dBFS; block duration and
  waveform timestamp checked.
- Aggregation of consecutive blocks: a single-sample pulse preserved in the
  display envelope and interval peak, even when the next block contains only zeros.
- Full-scale detection on I/Q components, silence without NaN/inf, window reset
  on gaps, and history bounded to ten seconds. Overflow resets preserve the
  level history and sweep origin while marking discontinuities; repeated gaps
  do not bypass the 100 ms update interval. Empty overflow reads mark the next
  nonempty block at the raw IQ tap. Scrolling snapshots expire old points even
  when the sample version does not change.
- Simulated reception without frames: amplitude updated with an empty
  constellation and RX packet count at zero, checking the pre-decoding tap.
- Amplitude view checked in the browser in simulation: envelope, dBFS selector,
  RMS/peak levels, history and independent pause.
- Fixed window: point coordinates unchanged as time passes, new sweep at ten
  seconds and restart on reset; fixed/scrolling selector and fixed Y scale
  checked in the GUI.
- FFT spectrum: known positive-bin tone with amplitude 0.5 measured at
  −6.0206 dBFS/bin, negative offset on the lower RF side, bin spacing and Hann
  equivalent noise bandwidth checked numerically.
- Max hold preserved at unchanged frequency and reset on center-frequency
  changes; silence produces finite JSON data, without NaN or infinity.
- GUI checked in simulation: 5855..5865 MHz spectrum centered at 5860,
  Max hold, and subsequent recentering at 5890 MHz (5885..5895 MHz).
- Indicative monitor cost on the development Mac: approximately 0.31 ms per
  65536-sample block; a single measurement, not a guarantee of RF throughput.

An indicative local measurement without Numba, using a single frame with a
500-byte payload: approximately 2.2 ms encoding, 21.3 ms decoding and 0.512 ms
airtime. This is not a statistical benchmark; it shows that the NumPy decoder
cannot sustain continuous traffic at full load. The IQ queue and counters
expose losses.

Not verified: RF compatibility with independent devices, sensitivity, actual USB
RX/TX streaming, PHY performance, compiled Numba, and the launcher's initial
online installation. `uhd_find_devices --args type=b200` found no B200 in the
available environment. The result should be considered an experimental
prototype verified in software, not a field-validated modem.

## Documentation translation checks

After translating the documentation and terminal help into English:

- `--help` displayed the translated option descriptions successfully.
- `zsh -n avvia.command` and `git diff --check` passed.
- The unittest suite ran 34 tests: 32 passed, including the software loopback,
  C++ encoding reference and UHD ABI checks. Two HTTP tests could not start
  their local server because the execution sandbox denied binding to
  `127.0.0.1` (`PermissionError: [Errno 1] Operation not permitted`).
  Those two HTTP results were not revalidated in this run.

## Linux port preparation checks

- Added `start-linux.sh` with a separate `.venv-linux` environment, plus Linux
  installation and USB setup instructions in LINUX.md.
- Bash syntax and `git diff --check` passed.
- A stub interpreter exercised six launcher argument combinations: default GUI,
  help, self-test, demo, terminal-only RX, and GUI without automatic browser
  opening on a specified port. Paths containing spaces, environment isolation
  and the missing-Python diagnostic were also checked.
- Mocked Linux library loading checked explicit path, environment override and
  system discovery precedence, plus the Linux missing-library diagnostic.
- The reference test supports clang++ or g++, a `.so` output on Linux, and UHD
  headers in standard Linux include directories. Its encoding and ABI checks
  passed on the development Mac after these changes.
- The existing suite again ran 34 tests: 32 passed; the two HTTP tests were
  blocked by the same sandbox restriction on binding a local server.
- No Linux runtime or Linux B200 USB/RF validation was performed. These are
  preparation checks on macOS, not evidence of Linux hardware interoperability.

## TX burst termination correction

A user hardware run reported UHD TX event `0x2` (underflow). Waveform submission
now sets SOB and EOB on the same non-empty send, allowing UHD to put EOB on the
final transport fragment instead of relying on a separate zero-length send
from Python. Regression coverage checks one-call submission, rejection of a
short send without retrying it as an intact burst, zero-progress timeout and
continued rejection of underflow as a successful transmission. Verification of
this change on the user's B200 is still pending.
