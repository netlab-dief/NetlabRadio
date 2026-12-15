# IEEE 802.11p Traffic Generator

A generator of vehicular (ITS-G5 / IEEE 802.11p) traffic for laboratory
experiments. Many virtual ITS stations produce complete 802.11p frames and the
Ettus B200 transmits them: you configure the stations, start the generator and
the radio sends their traffic for the chosen duration. It reuses the existing
PHY (`encode()`), UHD transport (`Radio.transmit()`), PCAP writer and
spectrum/waterfall code of this project.

Transmission is meant for a **closed, attenuated RF path** (cables and fixed
attenuators, or a shielded enclosure) towards a device under test, and is
bounded by the safeguards described in [Safeguards](#safeguards).

The generator contains no Decentralized Congestion Control (DCC) logic:
no DCC state machine, no adaptive rates, powers or gating, and the SHB
media-dependent octets reserved for DCC are always zero. CAM generation uses
`T_GenCamDcc = T_GenCamMin = 100 ms` permanently.

Files: `its_traffic.py` (stations, frames, queue, controller), the
**Traffic Generator** mode in `gui.html`, endpoints in `gui.py`,
the generator TX thread and limits in `ieee80211p_native.py`, tests in
`tests/test_traffic.py`.

## Frame spacing

In **Transmit**, **Frame spacing** offers **Default** and **Custom minimum gap**.
Default preserves the existing 100 leading and 1,000 trailing zero samples
(110 µs between back-to-back PPDUs at 10 MS/s). Custom replaces that padding
with no leading padding and a trailing gap of **0..1,000,000 µs**, rounded up
to whole samples (100 ns at 10 MS/s). The gap runs from the end of one PPDU
to the next preamble; it is a minimum, not a generation period. Station rate,
queue availability and workload can add silence. It does not implement EDCA,
AIFS, carrier sensing or backoff.

Repeatable IQ schedules this gap in the continuous sample stream. Live mode
uses the same padding but incurs additional software/USB/burst delays, so it
cannot guarantee an exact RF gap. UDP modem transmission keeps its default
padding. Changing spacing requires preparing a new scenario. Saved scenarios
retain their spacing; older archives load with default padding.

API configuration fields: `spacing_mode` (`default` or `custom`) and
`frame_gap_us` (default 110). The custom value is ignored in default mode.

## Repeatable IQ mode

The GUI defaults to **Repeatable IQ (RAM)**. Configure the existing station
groups, seed, workload and duration, then click **Prepare scenario in RAM**.
Preparation needs no radio and can be cancelled. It freezes the CAM content
(including ITS timestamps), scrambler seeds, encoded IQ and sample schedule.
**Transmit scenario** reuses that same prepared object on every run. Do not
prepare again between repetitions: a new preparation freezes a new content epoch.
Preparation and playback remain entirely in RAM, with no automatic scenario
files, temporary files or memory-mapped storage. **Save scenario…** optionally
downloads a file that **Load scenario…** can restore after restarting the app.

The planner uses integer indices at 10 MS/s (100 ns per sample), rounding
arrival times and session duration upward to sample boundaries. It simulates
the existing priority queue and its queue-full/expiry rules against a virtual
transmitter clock. By default every frame reserves 100 leading zero samples, its PPDU,
and 1,000 trailing zero samples, matching the padding of the live TX path.
Custom frame spacing replaces that padding as described above.
Frames that cannot finish within the duration are not sent. These padding
intervals are not EDCA, AIFS or backoff. Overload produces deterministic queues
and drops; exceeding the maximum transmitted frame count rejects preparation.

IQ is precoded once and retained as read-only complex64 frame buffers. Silence
is represented by indices and rendered into 65,536-sample blocks on demand.
A bounded 16-block queue feeds UHD; no encoder runs during TX. The scenario
RAM budget defaults to **512 MiB** and can be set to **64..8192 MiB** in the
GUI's **Scenario RAM budget** field, or initially with `--traffic-ram-mib`:

```sh
./avvia.command --traffic-ram-mib 1024
```

The reservation counts actual IQ bytes and PSDU lengths, plus allowances for
both template/run records, station state and streaming buffers. Dropped frames
retain their record/payload allowance but do not allocate IQ. The former fixed
32 KiB allowance per generated frame was overly conservative and has been
replaced. Preparation fails explicitly if the selected budget or frame-log
limit would be exceeded. RAM errors report the partial minimum requirement,
configured limit and IQ/record/buffer breakdown. Increase the budget or reduce
duration/load as appropriate. This is a per-scenario allocation budget, not a
limit on the complete Python process or UHD's internal buffers. Changing the
budget does not change IQ or the scenario identifier.

The radio reads its own clock and schedules one continuous burst 500 ms ahead.
Only the first block has a timestamp and SOB; only the last has EOB. There is
one final `BURST_ACK`, rather than one per CAM. Underflow, time/sequence error,
short send or missing final ACK invalidates the run: **no individual frame is
credited as RF-confirmed on a partial run**, even though some samples may have
left the radio. Stop terminates feeding and closes the burst; already queued
samples can still transmit. If cleanup cannot confirm closure, TX is latched
unavailable until the radio is stopped and reopened.

During a deterministic run the TX path is reserved: incoming UDP payloads are
discarded explicitly, and radio reconfiguration is refused. Preparation shows
its SHA-256 identifier, reserved RAM, planned frames/drops and planned airtime.
The session counters are precomputed totals; pending frames become confirmed
only after the final ACK. Radio timing and analog reproducibility require a
B200 RF validation; identical digital samples do not imply identical absolute
RF phase, power or channel conditions. There is no external PPS synchronization.

The existing **Live generator** mode and API default remain available.
For API clients, use `/api/action`:

- `traffic_configure` with the existing traffic settings invalidates a prepared
  scenario, as does uploading a new trace.
- `traffic_prepare`, settings `{ "duration_s": 10 }`, prepares asynchronously
  using the modem's configured amplitude. `traffic_cancel_prepare` cancels it.
- `traffic_start`, settings `{ "mode": "deterministic", "duration_s": 10,
  "acknowledge": "ISOLATED-ATTENUATED-LAB" }`, transmits the prepared scenario.
  The existing radio-readiness, sample-rate, gain and isolation checks still apply.
- `traffic_stop` interrupts transmission. `GET /api/traffic` reports the scenario,
  preparation/session state, final validity, actual scheduled hardware start
  (`scheduled_unix`, at the leading sample) and the radio settings of the run.

Changing duration or configuration requires a new preparation. For locally
prepared scenarios, changing the configured amplitude also requires preparing
again. Imported scenarios play their stored IQ amplitude unchanged.
`summary.json` also includes the sample-index schedule (`preamble_sample` and
PPDU sample length by frame UID). CAM timestamps stay frozen. In deterministic
mode, transmitted PCAP/CSV times remain in the frozen content epoch plus the
planned preamble offset; map that offset onto `scheduled_unix` for the actual
scheduled RF time. These are planned times, not separately measured per-frame
timestamps. Summary JSON and CSV are generated in memory; exports occur only
when requested. The existing modem RX PCAP capture is independent of scenario
storage.

### Saving and loading scenarios (optional)

1. Prepare a scenario and wait for **Scenario ready**.
2. Click **Save scenario…** and keep the downloaded `.n80211s` file.
3. In a later application session, click **Load scenario…** and select that file.
4. Check that the identifier and duration match, configure the radio, and click
   **Transmit scenario**. Do not prepare again to repeat the stored waveform.

Saving and loading are available without a radio, including in demo mode, and
are refused while the generator is running or preparing. Import restores the
traffic configuration, frame records, counters, sample schedule and exact IQ;
it never calls the encoder or regenerates CAMs. It does not start transmission.
CAM timestamps remain frozen, as do the scrambler seeds and digital amplitude.
For imported IQ, the modem's current `--amplitude` does not rescale the samples.
RF frequency, gain, antennas and other hardware settings are not applied by the
file: configure them for the experiment before starting the radio. Existing
radio readiness and TX safeguards still apply.

The file contains versioned JSON metadata, little-endian complex64 frame IQ,
and a SHA-256 integrity checksum. Silence is represented by sample indices,
not by a full-duration zero buffer. No pickle or executable objects are loaded.
The server streams downloads directly from the prepared RAM buffers, without
creating a server-side file. The browser writes the download only on request.
Uploads are decoded directly into RAM, without a temporary file. The loader
checks format/version, checksum and waveform identifier, duration/frame/RAM
limits, FCS, IQ values, sample lengths, schedule bounds and overlaps. A failed
import leaves the previously ready scenario intact. The per-scenario RAM
budget still applies; replacing a ready scenario can temporarily retain both
objects until validation finishes.

A file created from PCAP replay includes its frozen frames and IQ, so the
original PCAP is not needed to replay it. To generate a different scenario
from that trace, upload the source PCAP again.

The RAM budget field is applied when preparing, loading or starting a scenario.
It can be changed while idle without invalidating the prepared IQ. Lowering it
below a ready scenario's reservation prevents starting that scenario. Save/load
use the current budget, including their archive-size limits; the budget itself
is a local setting and is not frozen into a saved scenario.

API additions (same localhost host/token/origin checks as existing endpoints):

- `traffic_ram_budget` on `/api/action`, settings `{ "ram_mib": 1024 }`, changes
  the budget while idle. `GET /api/traffic` exposes `limits.ram_mib`.
- `GET /api/traffic/scenario` downloads the currently prepared/loaded scenario
  with `Content-Disposition` and a filename based on its identifier.
- `POST /api/traffic/scenario` accepts the binary file as the request body
  (`Content-Type: application/octet-stream`, `X-Control-Token` required).
  Success returns its scenario description; invalid files return HTTP 400.
- `GET /api/traffic` reports `scenario_imported` and the restored configuration;
  the existing `traffic_start` action with `mode: "deterministic"` replays it.

## Counters

| Counter | Meaning |
|---|---|
| **Generated** | Frames produced by the stations' traffic processes (message wrapped in BTP, GeoNetworking, LLC/SNAP and an 802.11 MAC header) |
| **Transmitted** | Bursts submitted to UHD and confirmed by `BURST_ACK` (the same success criterion as the existing UDP TX path) |
| **Dropped** | Split into: *queue full* (the station already had `queue_limit` frames waiting), *expired* (waited longer than the maximum wait), *refused* (a safeguard stopped the burst at the last check), *not sent* (still queued when the session ended) |
| **Measured RF occupancy** | Fraction of 8 µs windows of *received* IQ samples above an energy threshold, when the radio RX path delivers samples (`trx` mode) |

In live mode, generated = transmitted + dropped + still queued. During a
deterministic run, also include the frames pending final burst confirmation.
The mode also shows the **transmitted airtime ratio** (PPDU durations of the
transmitted bursts divided by elapsed time) and the **generated load** (the
same for every generated frame; it may exceed 100 %). For each transmitted
frame the delay from generation to submission to UHD is recorded. In
`--gui-demo` mode the generator cannot start (there is no radio).

## Virtual ITS stations

Stations are configured in groups (up to 32 groups, 512 stations in total).
Station *i* (counting across all groups) receives:

- MAC address `prefix + i` (24-bit index), with a 3-byte, unicast, locally
  administered prefix (default `02:11:00`); a single-station group can instead
  have a fixed MAC (used for trace replay);
- Station ID `station_id_base + i` (default base 1000), used in the CAM
  `ItsPduHeader` and implied by the GeoNetworking address;
- its own 802.11 sequence counter, transmit queue and statistics;
- two independent pseudo-random streams derived from the seed and the index:
  one for the traffic process (timing, mobility, payload), one for the PHY
  (scrambler seed). A station's generation times therefore do not depend on
  how many other stations exist (verified by a test).

Per-group parameters:

| Field | Values |
|---|---|
| Message | `cam` synthetic CAM · `generic` GN/BTP with an opaque payload · `pcap` MSDUs taken from the uploaded trace |
| Model | `etsi_cam` · `periodic` · `jitter` · `poisson` · `trace` (see below) |
| Rate (Hz), jitter | For `periodic`, `jitter` (± fraction of the period, uniform) and `poisson` |
| Size min/max | BTP payload of `generic` messages, uniform 0..1448 bytes (MSDU ≤ 1500 bytes) |
| PHY | The eight 802.11p rates at 10 MHz: 3, 4.5, 6, 9, 12, 18, 24, 27 Mbit/s (default 6 Mbit/s, QPSK 1/2) |
| AC | `AC_VO`, `AC_VI`, `AC_BE` (default), `AC_BK`: sets the QoS user priority and GN traffic class, and the order in which waiting frames leave (see below) |
| ITS-S type | CDD StationType: 5 passenger car (default), 15 roadside unit, etc. |
| Speed | Mean speed of the synthetic vehicle kinematics, m/s |
| BTP port | 0 = automatic: 2001 for CAMs, 65000 (arbitrary, non-ETSI test port) for generic payloads |
| Trace source | `all` or a source MAC selecting frames of the uploaded trace |

## Frame format

Every generated PSDU is a valid 802.11 frame and decodes with the existing
receiver (tested) and in Wireshark (tested with tshark 4.6.8: no malformed
packets or warnings, FCS good, CAM station IDs as configured):

```
802.11 QoS Data (FC 0x0088), DA ff:ff:ff:ff:ff:ff, SA station MAC,
       BSSID ff:ff:ff:ff:ff:ff (OCB wildcard), sequence, QoS UP from the AC
LLC/SNAP  AA AA 03 00 00 00 89 47
GeoNetworking v1 (EN 302 636-4-1): Basic header (LT 1 s, RHL 1),
       Common header (NH BTP-B, HT TSB/SHB, TC ID from the AC, PL),
       SHB: long position vector of the station + 4 zero octets
BTP-B (EN 302 636-5-1): destination port, port info 0
CAM  (EN 302 637-2 v1.4.1, CDD TS 102 894-2 v1.3.1; protocolVersion 2), UPER
FCS  CRC-32
```

The CAM contains the basic container, the high-frequency container
(basic vehicle or RSU) and, at most every 500 ms, a low-frequency container
with vehicle role, exterior lights and a path history of up to 23 points.
Position, heading, speed, acceleration and yaw rate come from simple planar
kinematics around a configurable origin (default 45.0 N, 10.0 E): a
mean-reverting speed, random accelerations and occasional curves. This makes
CAM sizes and ETSI-triggered rates realistic; it is not a road-traffic or
mobility model. Timestamps follow `TimestampIts` (ms since 2004-01-01,
including 5 leap seconds).

Not generated: ETSI TS 103 097 security headers, certificates and signatures
(real secured CAMs are typically 100–200 bytes longer — use generic messages
or a captured trace to reproduce such sizes), DENM/CPM or other message
types, multi-hop GeoNetworking, location tables or beaconing.

## Traffic models

- **`etsi_cam`** — EN 302 637-2 generation rules evaluated every
  `T_CheckCamGen` (configurable 10..100 ms, default 100 ms): a CAM is generated
  when at least 100 ms have elapsed and heading changed by > 4°, position by
  > 4 m or speed by > 0.5 m/s, or when 1000 ms have elapsed; after a
  dynamics-triggered CAM the interval is reused for the next 3 CAMs
  (`N_GenCam`). Stationary stations and RSUs therefore send at 1 Hz; a vehicle
  at ~50 km/h at about 3 Hz.
- **`periodic`** — fixed interval with a random initial phase per station.
- **`jitter`** — periodic with a uniform ± jitter on every interval.
- **`poisson`** — exponential inter-arrival times (randomised traffic).
- **`trace`** — replays the timestamps of the uploaded capture (see below).

## Transmission order (live mode)

A frame is handed to the radio at the instant it is generated. The radio
sends one burst at a time, so while it is busy new frames wait. Among waiting
frames the highest access category leaves first (`AC_VO`, then `AC_VI`,
`AC_BE`, `AC_BK`), and within one access category the oldest frame first.
A frame that has waited longer than **Attesa max in coda** (`max_wait_ms`,
default 100 ms) is dropped as *expired* instead of being sent late; each
station holds at most `queue_limit` waiting frames (default 32).

This is a priority queue in front of one transmitter, not 802.11 EDCA: there
are no AIFS, contention windows or backoff, no carrier sensing and no
collisions between virtual stations.

The modem's generator TX thread takes the next frame, re-checks the
safeguards, encodes it with `encode()` (the station's scrambler seed,
`--amplitude`) and calls `Radio.transmit()` under the existing TX lock, so
UDP-sourced traffic still works and is serialized with it. The modem footer
reports generator bursts (`TX generatore`) separately from UDP-sourced `TX`.
How many bursts per second the host sustains depends on frame length, USB
and the per-burst `BURST_ACK` wait; watch *expired* and the delay figures
when you raise the load.

### Workloads

The workload changes the traffic during the session; times count from the
start of the generator.

- **Statico** — the configured traffic for the whole session.
- **A gradini** — a list `time_s:level`; the level holds from each time.
- **Rampa** — linear from a start to an end level over a given time, then
  constant.

The level acts either as a **rate multiplier** (0..10) for the `periodic`,
`jitter` and `poisson` models (ETSI CAMs follow their dynamics and are not
scaled), or as the **fraction of active stations** (0..1, stations taken in
index order).

## PCAP-based replay

Upload a capture in the PCAP replay section.
Accepted: PCAP (µs or ns) and pcapng, link types Radiotap (127), IEEE 802.11
(105) and Ethernet carrying GeoNetworking (EtherType 0x8947, optionally VLAN
tagged). Only unprotected data frames with a payload are replayed; others are
counted and reported as skipped. The MSDU (everything after the MAC header,
without FCS) is kept byte for byte; the MAC header, sequence number and FCS
are rebuilt for the virtual station.

- **Create stations from trace** builds one station per unicast source MAC
  (up to 32), with that MAC, model `trace` and message `pcap`. Each station
  replays its source's frames with the original relative timing, scaled by
  the speed factor; with *Ripeti* the trace loops. Replayed payloads keep
  their original content (for example the original CAM station IDs and
  positions).
- A `pcap` message with another model reuses the trace MSDUs cyclically with
  synthetic timing.

Replay test: frames re-exported, re-imported and replayed keep identical
MSDUs and relative timing (microsecond resolution).

## GUI mode

Select **Traffic Generator** in the header mode switch (or open the URL with
`#traffic`). The SDR Modem and Traffic Generator modes are separate
workspaces; only the radio status and **Start radio / Stop radio** buttons in
the header are shared.

- **Session banner** (sticky) — grey `Generator idle · no transmission` when
  idle (with the result of the last session); red `TRANSMITTING from the B200`
  with elapsed/total time, a progress bar and a **Stop transmission** button
  while transmitting.
- **1 · Virtual stations** — MAC prefix, Station ID base, seed, queue limit,
  `T_CheckCamGen`, and the group table (columns grouped into Identity, Traffic,
  PHY/MAC, ITS station and Trace replay). Choosing a message or model keeps the
  other consistent (`etsi_cam` ↔ CAM, `trace` ↔ PCAP) and greys out fields the
  group does not use.
- **2 · Workload profile** — shape (static, steps, ramp), target and parameters.
- **3 · PCAP replay** — file upload, summary, *Create stations from trace*,
  replay speed, loop.
- **4 · Transmit** — safety notice, confirmation checkbox, duration, maximum
  queue wait, *Start generator* (asks for a browser confirmation), readiness
  message and limits. When the generator cannot start, the reason is shown
  below the button (for example the radio not running, `rx` mode or `tx_gain`
  above the limit).
- **Session results** — generated, transmitted (with mean and maximum delay),
  dropped (by cause), and channel occupancy (transmitted airtime, offered
  load, measured RF occupancy); plots of generation/transmission/drop rates
  and of airtime, measured occupancy, offered load and workload level.
- **Spectrum & waterfall** — the received IQ of the B200 with the same FFT
  and colour scale as SDR Modem mode (dBFS/bin, not calibrated). To see the
  generated traffic here you need an RF path from TX to RX with suitable
  attenuation; in `tx` mode there is no received signal.
- **Per-station statistics** — generated, transmitted, dropped, queued,
  generation and transmission rates, mean PSDU size, mean and 95th-percentile
  delay from generation to transmission, transmitted airtime.
- **Export** — PCAP of transmitted bursts (host time of submission) and
  of generated frames (time of generation, including dropped ones); CSV of
  stations, frames (status, transmit time and delay) and the 100 ms time
  series; JSON summary. PCAPs use the existing Radiotap writer (FCS present,
  10 MHz half-rate channel flags) and open in Wireshark. Export a PCAP after
  stopping the generator.
- **How it works** and **Limitations** — collapsible reference notes.

The frame log keeps up to 200 000 frames per session (`log_limit`); beyond
that, counters stay exact but exports are truncated and flagged. The
configuration (`traffic_configure` action) accepts these fields:

```json
{
  "seed": 1, "queue_limit": 32, "max_wait_ms": 100,
  "mac_prefix": "02:11:00", "station_id_base": 1000,
  "origin_lat": 45.0, "origin_lon": 10.0, "cam_check_ms": 100,
  "workload": {"kind": "ramp", "target": "rate", "steps": [[0, 1]],
               "start": 0.2, "end": 2.0, "ramp_s": 20},
  "trace_speed": 1.0, "trace_loop": true,
  "groups": [
    {"name": "cars", "count": 40, "message": "cam", "model": "etsi_cam",
     "speed_mps": 13.9, "encoding": 2, "ac": "AC_BE", "station_type": 5},
    {"name": "rsu", "count": 2, "message": "cam", "model": "periodic",
     "rate_hz": 1, "station_type": 15, "speed_mps": 0},
    {"name": "bulk", "count": 5, "message": "generic", "model": "poisson",
     "rate_hz": 20, "size_min": 300, "size_max": 900, "encoding": 4, "ac": "AC_VI"}
  ]
}
```

## Safeguards

Never radiate: 5.9 GHz ITS spectrum is regulated and shared with
safety-related services. Respect the maximum input power of the device under
test and of any receiver on the path, including the B200's own RX port if you
loop TX back.

All checks run in the server; those marked * are repeated by the TX thread
before every burst.

1. Nothing is sent until the generator is started in Traffic Generator mode (confirmation
   checkbox, browser confirmation, start button). `--traffic-no-hw-tx`
   disables the generator entirely; it is never available in `--gui-demo`.
   `--traffic-hw-tx` is still accepted and has no effect.
2. The radio must be running in `tx` or `trx` mode (SDR Modem mode), at exactly
   10 MS/s\*.
3. `tx_gain` must not exceed `--traffic-max-tx-gain` (default 0.9)\*; raising
   it during a session stops the session.
4. Explicit acknowledgement (checkbox plus browser confirmation; the API
   requires the string `ISOLATED-ATTENUATED-LAB`).
5. Bounded duration ≤ `--traffic-max-duration` (default 30 s, hard cap
   600 s), with a deadline\*, and at most `--traffic-max-frames` bursts per
   session (default 20 000)\*.
6. If the radio stops or a UHD error occurs, the session stops; frames still
   queued are counted as not sent.

```sh
./avvia.command --mode trx --tx-gain 0.3 --traffic-max-duration 20
```

Suggested procedure: connect the B200 TX port to the device under test
through attenuators; start the radio in SDR Modem mode (`trx` to also watch the
spectrum, with an attenuated loop to RX); configure stations; tick the
confirmation; start for a short duration (10 s); check that *transmitted*
follows *generated* and that delays are low; export the transmitted PCAP.

## Limitations

These limits are intrinsic to emulating many stations with one SDR and must
be considered when interpreting results:

- **Not independent radios.** All virtual stations share one B200 with one
  TX chain, one oscillator, one antenna port and one gain. They have no
  independent carrier frequency offsets, clock drifts, transmit powers,
  positions or antenna patterns. A receiver sees a single transmitter with
  many MAC addresses.
- **No simultaneous transmissions, no collisions.** Bursts leave one at a
  time. Two stations that generate at the same instant are sent one after the
  other; the traffic never contains real collisions between virtual
  stations.
- **No channel access.** No CCA, AIFS or backoff: the radio does not listen
  before transmitting and does not defer to other devices on the channel.
  The access-category order only sorts frames waiting in the generator.
- **Propagation.** None: no path loss, shadowing, fading, Doppler or delay;
  geometry exists only in the CAM content.
- **Hidden and exposed terminals.** Not representable with one transmitter.
- **Timing.** Live mode is host-driven and waits for each burst ACK.
  Repeatable IQ mode uses one continuous timed burst; host/USB starvation
  invalidates a run. Sustained streaming and RF timing need hardware validation.
- **Measurement.** Measured occupancy is uncalibrated energy detection on
  whatever the RX path delivers (including other signals and the B200's own
  leakage); it depends on gain and on the noise-floor estimate (minimum of
  recent per-block 10th percentiles + 10 dB), which rises if the channel is
  almost continuously busy. Overflows reduce the sample coverage.
- **Content.** No security envelope, no DCC, simplified kinematics, CAM
  containers limited as described above. Replayed traces keep their original
  payload content.
