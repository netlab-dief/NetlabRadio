# IEEE 802.11p Traffic Generator

A generator of realistic vehicular (ITS-G5 / IEEE 802.11p) traffic for
controlled laboratory experiments. It produces complete 802.11p frames from
many virtual ITS stations, schedules them with a simulated EDCA channel-access
model, and records what was generated, scheduled, transmitted and measured.
It reuses the existing PHY (`encode()`, `Receiver`), UHD transport
(`Radio.transmit()`), PCAP writer and spectrum/waterfall code of this project.

**Offline simulation is the default.** Nothing is transmitted unless the
radio is running and a bounded hardware session is explicitly armed in the
GUI with the confirmation checkbox (see
[Hardware transmission](#hardware-transmission-isolated-rf-lab-only)).

The generator contains no Decentralized Congestion Control (DCC) logic:
no DCC state machine, no adaptive rates, powers or gating, and the SHB
media-dependent octets reserved for DCC are always zero. CAM generation uses
`T_GenCamDcc = T_GenCamMin = 100 ms` permanently.

Files: `its_traffic.py` (engine), the **IEEE 802.11p Traffic Generator** tab
in `gui.html`, endpoints in `gui.py`, a TX worker and CLI options in
`ieee80211p_native.py`, tests in `tests/test_traffic.py`.

## Four quantities that are never mixed

| Counter | Meaning | Available |
|---|---|---|
| **Generated** | Frames produced by a station's traffic process (application/facility message wrapped in BTP, GeoNetworking, LLC/SNAP and an 802.11 MAC header) | Always |
| **Scheduled** | Generated frames given a transmission start time by the EDCA simulator. Includes frames involved in simulated collisions. Excludes queue drops and frames still queued at the end | Always |
| **Transmitted** | Bursts submitted to UHD and confirmed by `BURST_ACK` (the same success criterion as the existing UDP TX path) | Hardware sessions only |
| **Measured RF occupancy** | Fraction of 8 µs windows of *received* IQ samples above an energy threshold | Whenever the radio RX path delivers samples |

In addition the tab shows two *estimates*: the **simulated channel busy
ratio** (union of simulated transmission intervals divided by elapsed time)
and the **offered load** (sum of airtime of all generated frames divided by
elapsed time; it may exceed 100 %). During a real-time simulation it also
shows the energy-detected occupancy of the **synthetic baseband** used for
the spectrum display; this is a consistency check of the detector, not an RF
measurement. In the `--gui-demo` mode, the "measured" value comes from the
demo's software loopback and is labelled as such.

## Virtual ITS stations

Stations are configured in groups (up to 32 groups, 512 stations in total).
Station *i* (counting across all groups) receives:

- MAC address `prefix + i` (24-bit index), with a 3-byte, unicast, locally
  administered prefix (default `02:11:00`); a single-station group can instead
  have a fixed MAC (used for trace replay);
- Station ID `station_id_base + i` (default base 1000), used in the CAM
  `ItsPduHeader` and implied by the GeoNetworking address;
- its own 802.11 sequence counter, EDCA state, queue and statistics;
- two independent pseudo-random streams derived from the seed and the index:
  one for the traffic process (timing, mobility, payload), one for the MAC
  (backoff, scrambler seed). A station's generation times therefore do not
  depend on how many other stations exist or on channel contention
  (verified by a test).

Per-group parameters:

| Field | Values |
|---|---|
| Message | `cam` synthetic CAM · `generic` GN/BTP with an opaque payload · `pcap` MSDUs taken from the uploaded trace |
| Model | `etsi_cam` · `periodic` · `jitter` · `poisson` · `trace` (see below) |
| Rate (Hz), jitter | For `periodic`, `jitter` (± fraction of the period, uniform) and `poisson` |
| Size min/max | BTP payload of `generic` messages, uniform 0..1448 bytes (MSDU ≤ 1500 bytes) |
| PHY | The eight 802.11p rates at 10 MHz: 3, 4.5, 6, 9, 12, 18, 24, 27 Mbit/s (default 6 Mbit/s, QPSK 1/2) |
| AC | `AC_VO`, `AC_VI`, `AC_BE` (default), `AC_BK` |
| ITS-S type | CDD StationType: 5 passenger car (default), 15 roadside unit, etc. |
| Speed | Mean speed of the synthetic vehicle kinematics, m/s |
| BTP port | 0 = automatic: 2001 for CAMs, 65000 (arbitrary, non-ETSI test port) for generic payloads |
| Trace source | `all` or a source MAC selecting frames of the uploaded trace |

Each station has one EDCA function (one access category). Internal
contention between several ACs of the same station is not modelled.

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

### Workloads (offline simulation)

Static, step and ramp workloads apply to real-time and batch simulation; a
hardware session accepts only a static workload. The level acts on either:

- **rate** — a multiplier (0..10) of the rate of `periodic`, `jitter` and
  `poisson` stations (ETSI CAM triggering is governed by dynamics and is not
  scaled); with a level of 0 the process is idle and re-evaluated every 100 ms;
- **stations** — the fraction (0..1) of stations, in index order, that
  generate traffic.

Step workloads are lists of `time_s:level` pairs; ramps go linearly from a
start to an end level over a given time and then stay at the end level.

## EDCA channel-access simulation

A discrete-event simulator with integer-nanosecond time and 802.11p
(10 MHz) timing: slot 13 µs, SIFS 32 µs, AIFS = SIFS + AIFSN × slot, PPDU
duration 40 µs + 8 µs × ⌈(22 + 8 × length)/N_DBPS⌉ (equal to the length of the
waveform produced by `encode()`, verified for all rates). Default
`dot11OCBActivated` parameters:

| AC | AIFSN | CWmin | CWmax | AIFS |
|---|---|---|---|---|
| AC_VO | 2 | 3 | 7 | 58 µs |
| AC_VI | 3 | 7 | 15 | 71 µs |
| AC_BE | 6 | 15 | 1023 | 110 µs |
| AC_BK | 9 | 15 | 1023 | 149 µs |

Procedure: a frame arriving at an empty queue while the medium has been idle
for at least AIFS with a zero backoff counter is transmitted immediately;
if the medium is busy a backoff is drawn from [0, CW]; counters decrement per
idle slot after AIFS and freeze while the medium is busy; after every
transmission the station draws a post-transmission backoff. Broadcast frames
have no ACK and no retransmission, so CW always stays at CWmin (and CWmax is
never reached). Transmissions starting within 8 µs of each other (an
approximation of aCCATime) collide; all frames involved are marked collided.
Optionally (default on) stations that did not take part in a collision defer
EIFS − DIFS = SIFS + ACK time at 3 Mbit/s (120 µs) extra. Per-station FIFO
queues have a configurable limit (default 32); arrivals at a full queue are
dropped.

Under saturation, broadcast with a fixed CWmin leads to high collision
ratios; this is expected behaviour of the 802.11p broadcast access, not an
artefact of the generator.

## PCAP-based replay

Upload a capture in the tab (or pass `--traffic-trace` on the command line).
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

## GUI tab

Open the **IEEE 802.11p Traffic Generator** tab (or the URL with `#traffic`).

- **Stazioni virtuali** — global MAC prefix, Station ID base, seed, queue
  limit, `T_CheckCamGen`, and the group table.
- **Profilo di traffico e carico** — duration, workload type and target, EIFS,
  synthetic noise and per-station level spread for the display.
- **Replay PCAP** — upload, summary, *Crea stazioni dal trace*, speed, loop.
- **Esecuzione** — *Avvia simulazione in tempo reale* (paced to the wall
  clock, synthetic spectrum and waterfall), *Simulazione batch* (as fast as
  possible, no IQ), *Ferma*; progress and state.
- **Trasmissione hardware** — collapsed by default; see below.
- **Statistiche** — the four counters above, aggregate generation rate
  (last second and mean), collision ratio, queue drops, simulated busy ratio,
  offered load, synthetic and measured occupancy, EDCA parameters; plots of
  generation/scheduling/collision rates and of busy ratio/offered load/
  workload level over time.
- **Spettro e waterfall** — source *automatic* (synthetic in simulation,
  received IQ in hardware sessions), *synthetic baseband* or *IQ received by
  the B200*. The synthetic baseband sums representative waveforms of the
  scheduled frames (one per length and rate, produced by `encode()`), with a
  random per-station level and phase and Gaussian noise; it is computed for
  display only and never transmitted. The FFT, levels and waterfall encoding
  are those of the modem tab (dBFS/bin, not calibrated).
- **Statistiche per stazione** — generated, scheduled, collided, dropped,
  transmitted, generation rate, mean PSDU size, mean and 95th-percentile
  access delay (generation to start of transmission), airtime.
- **Esportazione** — PCAP of scheduled frames (time = simulated transmission
  start; includes collided frames), generated frames (time = generation) and
  transmitted bursts (host time when the burst was submitted); CSV of
  stations, frames and the 100 ms time series; JSON summary. PCAPs use the
  existing Radiotap writer (FCS present, 10 MHz half-rate channel flags) and
  open in Wireshark. Export a PCAP after stopping the session.

The frame log keeps up to 200 000 frames per session (`log_limit`); beyond
that, counters stay exact but exports are truncated and flagged.

## Command-line offline simulation

```sh
./avvia.command --traffic-sim scenario.json --traffic-out results/
./avvia.command --traffic-sim - --traffic-duration 30          # built-in defaults
./avvia.command --traffic-sim replay.json --traffic-trace capture.pcapng
```

No radio is opened; `--freq` only sets the Radiotap channel in the PCAPs.
Output: `summary.json`, `stations.csv`, `frames.csv`, `timeseries.csv`,
`generated.pcap`, `scheduled.pcap`. A configuration contains any subset of
these fields (omitted fields take the defaults shown):

```json
{
  "seed": 1, "duration_s": 60, "queue_limit": 32, "eifs_after_collision": true,
  "mac_prefix": "02:11:00", "station_id_base": 1000,
  "origin_lat": 45.0, "origin_lon": 10.0, "cam_check_ms": 100,
  "workload": {"kind": "ramp", "target": "rate", "steps": [[0, 1]],
               "start": 0.2, "end": 2.0, "ramp_s": 60},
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

The same seed and configuration reproduce the same frames, timings and
statistics; batch and incremental (real-time) advancing produce identical
schedules (tested).

## Hardware transmission (isolated RF lab only)

Hardware sessions exist to feed generated frames into a device under test
over a **closed, attenuated RF path**: coaxial cables and fixed attenuators,
or a shielded enclosure. Never radiate: 5.9 GHz ITS spectrum is regulated and
shared with safety-related services. Respect the maximum input power of the
device under test and of any receiver on the path, including the B200's own
RX port if you loop TX back.

Safeguards, all enforced in the server and re-checked by the TX thread before
every burst:

1. No burst is sent until a session is armed in the tab (confirmation
   checkbox, browser confirmation, start button). `--traffic-no-hw-tx`
   disables hardware sessions entirely; they are never available in
   `--gui-demo`. `--traffic-hw-tx` is still accepted and has no effect.
2. The radio must be running in `tx` or `trx` mode (modem tab), at exactly
   10 MS/s.
3. `tx_gain` must not exceed `--traffic-max-tx-gain` (default 0.5); raising
   it during a session aborts the session.
4. Explicit acknowledgement (checkbox plus browser confirmation; the API
   requires the string `ISOLATED-ATTENUATED-LAB`).
5. Bounded duration ≤ `--traffic-max-duration` (default 30 s, hard cap
   600 s), with a server-side deadline, and at most `--traffic-max-frames`
   bursts (default 20 000).
6. Static workload only.
7. If the radio stops or a UHD error occurs, the session aborts; queued
   bursts are counted as not sent.

```sh
./avvia.command --mode trx --tx-gain 0.3 --traffic-max-duration 20
```

The scheduler runs up to 100 ms ahead of the wall clock and hands frames to
the modem's TX thread, which waits until each frame is due, encodes it with
`encode()` (the station's scrambler seed, `--amplitude`) and calls the
existing `Radio.transmit()` under the existing TX lock (UDP-sourced traffic
still works and is serialized with it). Bursts later than the configured
maximum (default 50 ms) are not sent and are counted as late. Frames in a
simulated collision are skipped by default or, if selected, sent one after
the other. Lateness relative to the scheduled start is recorded per burst.
The modem footer reports generator bursts (`TX generatore`) separately from
UDP-sourced `TX`.

## Limitations

These limits are intrinsic to emulating many stations with one SDR and must
be considered when interpreting results:

- **Not independent radios.** All virtual stations share one B200 with one
  TX chain, one oscillator, one antenna port and one gain. They have no
  independent carrier frequency offsets, clock drifts, transmit powers,
  positions or antenna patterns. A receiver sees a single transmitter with
  many MAC addresses.
- **Simultaneous transmissions.** The radio sends one burst at a time.
  Overlapping transmissions exist only in the simulator; in hardware they are
  omitted or serialized. Hardware traffic therefore never contains real
  collisions, and at high load the serialized burst rate is bounded by USB,
  host scheduling and the per-burst `BURST_ACK` wait. Compare *scheduled*
  with *transmitted*.
- **Collisions.** Modelled as a binary event within an 8 µs window, without
  capture effect, partial overlap, SINR or PHY reception. A simulated
  collision does not say whether a real receiver would decode one of the
  frames.
- **Propagation.** None: no path loss, shadowing, fading, Doppler or delay.
  The per-station levels of the synthetic spectrum are cosmetic.
- **Channel sensing.** Carrier sensing is ideal and internal to the
  simulator: every station hears every other instantly. The real radio does
  not perform CCA before transmitting and does not react to other devices on
  the channel; external traffic does not influence the schedule.
- **Hidden and exposed terminals.** Not representable: there is a single
  collision domain.
- **Timing.** In hardware, timing is host-driven (no timed UHD bursts);
  jitter of milliseconds is possible. In simulation, time is exact but EDCA
  is simplified (one AC per station, no TXOP, no internal collisions).
- **Measurement.** Measured occupancy is uncalibrated energy detection on
  whatever the RX path delivers (including other signals and the B200's own
  leakage); it depends on gain and on the noise-floor estimate (minimum of
  recent per-block 10th percentiles + 10 dB), which rises if the channel is
  almost continuously busy. Overflows reduce the sample coverage.
- **Content.** No security envelope, no DCC, simplified kinematics, CAM
  containers limited as described above. Replayed traces keep their original
  payload content.
