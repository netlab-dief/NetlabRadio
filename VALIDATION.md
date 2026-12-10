# Validation performed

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
