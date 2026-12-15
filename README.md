# IEEE 802.11p on the B200, without GNU Radio

Experimental standalone implementation in Python, NumPy and libuhd, with a local
browser GUI. It does not import GNU Radio, gr-foo, gr-ieee802-11, Gqrx or
gr-fosphor. Numba is optional and accelerates Viterbi decoding; the launcher
attempts to install it once.

## IEEE 802.11p Traffic Generator

The GUI has a second mode, **Traffic Generator** (switch in the header), that
transmits vehicular network traffic from up to 512 virtual ITS stations
through the B200, each station with its own MAC address and Station ID. It
builds valid 802.11p frames (QoS Data in OCB mode, LLC/SNAP, GeoNetworking
single-hop broadcast, BTP-B and synthetic CAMs or opaque payloads) and
replays PCAP/pcapng traces. Periodic, randomized (Poisson/jitter), ETSI CAM
triggering and trace-based models are available, with static, step and ramp
workloads. Each frame is sent when it is generated; while the radio is busy,
waiting frames leave in access-category order (AC_VO first). The mode reports
generated, transmitted and dropped frames and measured RF occupancy
separately, with per-station statistics, plots, RX spectrum/waterfall, PCAP
and CSV export.

Transmission is intended for isolated, attenuated lab setups: each session is
started in that mode with a confirmation checkbox and is bounded in duration,
frame count and TX gain (`--traffic-no-hw-tx` disables the generator). One
SDR is not equivalent to many independent radios. See
[TRAFFIC_GENERATOR.md](TRAFFIC_GENERATOR.md) for the frame format, models,
transmission order, safeguards and limitations. It contains no DCC logic.

```sh
./avvia.command --mode trx --tx-gain 0.3       # then switch to Traffic Generator mode
```

## Manual frequency and bandwidth controls

The GUI now accepts numeric radio settings, with the original channel and
5/10/20 MS/s preset menus retained as shortcuts (plus wide-span spectrum presets
at 30.72, 40, 50, 56 and 61.44 MS/s, the B200 maximum):

| GUI field | Unit | Accepted input |
|---|---|---|
| `Center frequency` | MHz | 70..6000, including values outside the preset channels |
| `Sample rate` | MS/s | 0.0625..61.44, subject to actual UHD/device support |
| `Analog RF filter` | MHz | 0 = automatic, or 0.2..56 for the analog filter |

Use **Apply frequency & bandwidth**, press Enter, or leave a numeric field to
apply an edit. Radio settings are not submitted for every partially typed
number. The applied-settings line shows the active center/sample rate, plus
the RX/TX analog bandwidth read back from UHD when hardware is available.
Existing presets remain available. Spectrum and waterfall always span
`center ± sample_rate/2`; changing the RF filter does not change that X axis.

The sample rate and analog RF filter bandwidth are different parameters.
With filter value 0, the requested analog bandwidth follows the sample rate,
clamped to 0.2..56 MHz. A narrower analog filter attenuates frequencies outside
its passband while leaving the sampled frequency interval unchanged. UHD may
coerce the analog bandwidth; the GUI reports the hardware readback. If UHD
cannot realize the requested sample rate within 1 S/s, the modem stops and
reports both values rather than plotting samples on an incorrect axis.

The input limits are application bounds, not a guarantee that every possible
combination works on every device, USB connection or clock configuration.
Larger sample rates increase USB and CPU load. A custom rate changes the OFDM
symbol timing as well as the spectrum span; it does not automatically resample
an external IEEE 802.11 signal. 802.11p uses 10 MS/s; the existing 5/20 MS/s
presets remain available. Other rates are primarily useful for spectrum
observation or deliberately matching another nonstandard waveform.
PCAP omits the legacy RATE field at nonstandard sample rates rather than
reporting a misleading or out-of-range standard PHY bitrate.

Equivalent command-line settings are in Hz/S/s:

```sh
./avvia.command --freq 433920000 --sample-rate 2400000 --rf-bandwidth 1500000
```

References for the B200 hardware bounds:
[Ettus B200/B210 knowledge base](https://kb.ettus.com/B200/B210/B200mini/B205mini)
and [UHD B2x0 manual](https://files.ettus.com/manual/page_usrp_b200.html).

## Waterfall spectrogram

The **Waterfall** card (its **Show** checkbox is enabled by default) displays a
spectrogram below the spectrum plot. The horizontal axis stays centered on the selected
RF frequency, the newest FFT appears at the top, and color represents the
digital level in dBFS/bin. This view is independent of packet decoding and
does not require valid 802.11p frames.

- Choose a visible history of **5, 10 or 30 seconds**.
- Set **Min dBFS/bin** and **Max** to adjust the color range; Min must be lower
  than Max. The initial range is −100 to −20 dBFS/bin.
- **Pause** in the waterfall card freezes only this display. The radio and other plots
  continue running. The existing amplitude pause also pauses the waterfall.
- Hiding or pausing the display leaves the backend's bounded history active;
  resuming retrieves the available rows, up to the last 30 seconds.

Rows use the same FFT snapshots as the centered spectrum, reduced to at most
512 columns by preserving the maximum within each group of bins. Transport
levels are quantized at 0.5 dB and clipped to −160..+20 dBFS/bin. The browser
requests only new rows instead of repeatedly downloading the entire history.
Each row represents a monitoring snapshot of roughly 100 ms; intervals with
no FFT are drawn dark rather than interpolated. The time axis is relative to
the latest monitoring FFT and is not a hardware timestamp or a calibrated
time-frequency measurement. Color levels are digital, not calibrated dBm.

Changing the center frequency, sample rate or FFT grid, or resetting the
receiver, clears the history to avoid mixing incompatible frequency axes.

### Interactive 3D spectrogram

Click **Open 3D spectrogram** in the waterfall card to open a resizable
3D window. The surface shows RF frequency in MHz, time relative to the latest
FFT, and digital level in dBFS/bin as both height and color. Drag the surface
to rotate it; use the mouse wheel or the **+ / −** buttons to zoom.
**Reset view** resets the camera; **Close** or Escape closes the window.

The window has its own **5 / 10 / 30 s** duration and **Min / Max dBFS/bin**
range. Heights outside this range are clipped. **Pause 3D** freezes its data
and frequency axis while still allowing rotation, zoom and scale changes.
The radio and 2D plots continue running. **Pause** in the received-signal card also freezes 3D.
The 3D window continues receiving FFTs when the 2D waterfall is hidden or paused.
After resuming, it retrieves the backend's available history (up to 30 seconds).
A retune or acquisition reset clears live history; a paused view keeps its
snapshot until resumed.

Rendering is entirely local, with no added packages or external assets. It runs
only while the window is open, at up to about five updates per second, and
reduces frequency data to at most 128 columns using peak pooling. Time gaps
over 350 ms are left disconnected. This is the same monitoring FFT history as
the 2D waterfall, with the same timing and calibration limitations; it is not
a continuous spectrogram of every IQ sample.

## Getting started (macOS)

For Linux installation, USB permissions, firmware images and launch commands,
see [LINUX.md](LINUX.md). The same Python modem and browser GUI are used on
both platforms; `avvia.command` is the macOS launcher and `start-linux.sh`
is the Linux launcher. The steps in this section are for macOS.

UHD is already installed on the Mac used to prepare this project. On another Mac:

```sh
brew install uhd python@3.13
```

From the directory containing this file:

```sh
./avvia.command --self-test
./avvia.command --mode trx --freq 5860000000
```

The launcher creates a local Python environment and installs NumPy on first use
(Internet access is required only for installation). Subsequent launches reuse
the environment. Double-clicking `avvia.command` opens the GUI in the default
browser and starts RX and TX with the default settings. If the B200 is unavailable,
the GUI stays open and displays the error; it does not substitute simulated data
for radio data. If standard UHD images cannot be found, it downloads the B200
images into the application's `uhd-images` directory using the installed UHD
downloader (and `requests`). The software self-test and `--help` neither download
images nor open the radio. The first run with Numba may take a few seconds to
compile the decoder. Do not run Gqrx or other applications that open the same
B200 at the same time.

## GUI: controls from the original flowgraph

The `NetlabRadio` window is recreated in the local browser. It is not the original
Qt window and does not reproduce its theme, context menus or borders pixel for
pixel. The data, control choices, control order and main plot correspond to
those in `SDR/ieee80211p.py`:

| Element | Implementation |
|---|---|
| `tx_gain` | Slider and numeric value, 0..1, step 0.01, default 0.9 |
| `samp_rate` | Numeric MS/s input; 5 / 10 / 20 presets retained, plus 30.72 / 40 / 50 / 56 / 61.44 for wide-span spectrum viewing; default 10 |
| `lo_offset` | 0 / 6000000 / 11000000 Hz |
| RX `gain` | Slider and numeric value, 0..1, step 0.01, default 0.75 |
| `freq` | Numeric MHz input, plus the same 67 channel/frequency/11a-g-p presets |
| `encoding` | **UDP TX encoding**: the same eight BPSK, QPSK, 16QAM and 64QAM radio buttons; applies only to frames built from UDP datagrams (RX detects the rate from SIGNAL) |
| `chan_est` | LS / LMS / Linear Comb / STA, connected to the decoder |
| Constellation | Latest 480 samples from the 48 data subcarriers, blue, I/Q axes −2..+2, 100 ms refresh |

The plot uses equalized symbols before the FCS check, at the same functional
point as the original `carrier` connection. It can therefore show constellations
from frames that subsequently fail CRC validation. It does not show raw IQ or
generate artificial points when the radio is not receiving packets.
The grid and autoscaling are initially disabled, as in the flowgraph; they can
be enabled using the controls above the plot. **Pause** freezes only the
display, leaving the radio running. All GUI labels are in English.

Parameter changes are applied to the modem: changes to frequency, LO, sample
rate or equalizer restart synchronization, and IQ blocks captured before the
change are discarded. UHD access is serialized at read/burst boundaries.
Configuration is not changed while a thread is using the same radio path.
A UHD error stops the modem and is displayed in the GUI.

**Stop radio** (header) stops RX/TX; **Start radio** reopens the radio. Each new capture
reuses the configured filename and overwrites any previous capture at that path. Closing the browser tab alone
does not terminate the server: use Stop, or press Ctrl-C in the terminal to
close the application as well.

To try the GUI without connecting a radio:

```sh
./avvia.command --gui-demo
```

Simulation is explicitly labeled and uses the actual modem in software loopback
with noise/CFO. It does not open UHD, transmit RF or write PCAP files.
For terminal-only operation, use `./avvia.command --no-gui`.
When running Python directly, add `--gui` to enable the GUI:

```sh
python ieee80211p_native.py --gui
```

The page and APIs are served exclusively on `127.0.0.1`, without external web
resources. An available port is selected automatically; use `--gui-port 8765`
to select one explicitly, and `--no-browser` to open the URL manually.

### Received signal amplitude

The default view is **Spectrum (frequency)**: the X axis shows RF frequency in MHz, fixed at
`freq ± sample_rate/2`. For example, a center frequency of 5860 MHz and a sample
rate of 10 MS/s give an axis from 5855 to 5865 MHz. A dashed line marks the
center frequency. Changing `freq` recenters the spectrum; changing the sample
rate updates the span. The axis does not scroll with time.

The blue trace is the FFT of the raw IQ block retained by the monitor.
It uses 2048-point complex FFTs, a Hann window and power averaging over complete,
non-overlapping segments of the block. For shorter blocks, the FFT size is
reduced to the available power of two. At 10 MS/s the bin spacing is approximately
4883 Hz; the equivalent noise bandwidth of the Hann window is approximately
1.5 bins. This is not a spectrum analyzer with calibrated RBW.

Normalization preserves coherent amplitude: a complex sinusoid with amplitude 1
exactly on a bin produces a peak of 0 dBFS/bin. The per-bin level is neither
spectral density per Hz nor RF power in dBm. RMS and peak in the readouts still
refer to time-domain samples. The initial scale is dBFS, with a fixed Y axis
from −120 to +6.

**Max hold** adds an orange trace showing the maximum for each bin, retained
since the start of capture even when the checkbox is disabled. It resets on
reset or a change of frequency, sample rate or FFT size. Any LO offset is not
added to the labels: UHD has already compensated for that offset in the IQ
samples returned to the application.

For the previous oscilloscope view, select **Amplitude over time**. Time history is hidden by default and can be enabled with
**Level history**. The fixed-window/scrolling
controls apply only to that history, not to the RF spectrum.

The **Received spectrum / Received signal** panel is
connected directly to the samples returned by UHD, before the decoding queue
and packet detection. It also works with noise, non-802.11p transmissions and
undecodable packets. It does not require valid frames in the constellation plot
or RX counters.

- Time-domain envelope plot of `|I+jQ|`, with a linear or dBFS scale.
- RMS and peak, both shown as numeric amplitude and in dBFS.
- RMS and peak history for the latest ten seconds.
- Indicator for I/Q samples close to digital full scale.
- Independent amplitude-display pause, without stopping RX/TX.

The **History** selector, visible when history is
enabled, offers two modes:

- **Fixed window · 0–10 s**, the default: each point
  stays in the same position, the axis remains at 0–10 seconds, and a new sweep
  starts at the end. The window also restarts after a reset or a new capture.
- **Scrolling · last 10 s**: earlier points move
  left to keep the latest ten seconds visible. The display also advances when
  no new samples arrive; old measurements leave the window after ten seconds.

The **Fixed Y axis** checkbox, initially enabled, keeps the
upper plot's amplitude range at 0–1.5 on the linear scale, or −120 to +6 dBFS.
When disabled, the upper limit follows the current peak. History has a separate
**Auto Y axis** checkbox, enabled by default, to make small level changes
visible. Its range follows the visible RMS/peak values with a minimum span of
12 dB; disabling it restores −120..+6 dBFS. A dashed cursor marks the most recent
measurement, and a readout shows the number of points and current levels.
The fixed-window mode keeps the X axis fixed, while new points keep arriving.
To freeze the entire amplitude display, use
**Pause** in the received-signal card; radio data continues to be processed.
These display options do not change B200 configuration or capture.

RMS and peak aggregate all blocks read from the radio between updates, at a
maximum update rate of approximately 10 Hz. The time-domain plot displays the
block with the highest peak in that interval; its time axis in microseconds
refers to that block. Reduction to 256 intervals preserves minima and maxima,
so a narrow pulse is not lost through simple display subsampling.
This is not a continuous history of every sample, and it does not reconstruct
samples lost before delivery by UHD. After an overflow or a reconfiguration
that resets RX, the integration window restarts. An overflow preserves the
RMS/peak history and its ten-second sweep origin; a break in the line marks
the discontinuity. Time gaps longer than 500 ms are also left unconnected.
Reconfiguration and a new capture still clear the history. FFT and waterfall
state continue to reset on a reported overflow.

Definitions: `RMS = sqrt(mean(I²+Q²))`, `peak = max(|I+jQ|)` and
`dBFS = 20 log10(amplitude)`, referenced to complex amplitude 1.
Zero measurements use a numerical floor of −160 dBFS; the dBFS plot has a lower
limit of −120 dBFS. The full-scale indicator checks
`max(|I|,|Q|) >= 0.999`: it describes the digital samples delivered by UHD and is
not a definitive diagnosis of ADC or RF front-end saturation. Levels are not
calibrated in dBm and also depend on the configured RX gain. If the stream
stops, the GUI indicates that the last measurement is no longer live while
keeping the latest capture visible.

If firmware/FPGA images must be installed manually, use the downloader supplied
with UHD. With Homebrew it is normally located at:

```sh
python3 /opt/homebrew/opt/uhd/lib/uhd/utils/uhd_images_downloader.py
```

If the default image directory is not writable:

```sh
python3 /opt/homebrew/opt/uhd/lib/uhd/utils/uhd_images_downloader.py --types b2xx --install-location "$PWD/uhd-images"
UHD_IMAGES_DIR="$PWD/uhd-images" ./avvia.command
```

Do not install a PyPI package named `uhd`: the application uses the C library
installed by Homebrew directly. Its path can be specified with
`--uhd-library /path/to/libuhd.dylib` or `UHD_LIBRARY`.


## Capture and receive diagnostics

The GUI reports the actual absolute capture path, flushed bytes, saved frames
and open/closed status. The 24-byte header is flushed immediately, even without
received frames. The configured filename is reused and any existing file at that path is overwritten
when a new capture starts; no timestamp/collision suffix is added.

Enable **Also save frames with bad FCS** or pass `--save-bad-fcs` to retain reconstructed
frames with invalid CRC. Their original checksum bytes are preserved and the
Radiotap BADFCS flag is set. Only valid-FCS frames are forwarded over UDP.
Unreconstructible PHY data cannot be represented as an 802.11 frame.

Counters distinguish STF detections, LTF acquisition failures, SIGNAL errors,
SERVICE errors, pilot failures and invalid FCS. Failed acquisition attempts are
not counts of unique transmitted packets. Overflow and lost-block counters
identify missing samples. Decoder milliseconds and load are measured per IQ
block; load above 1 means processing that block took longer than its sample
duration. These values fluctuate and do not establish end-to-end capacity.
The footer also reports the selected connectors and whether Numba is active.

For a standard 10 MHz 802.11p signal, select **10 MS/s**. Arbitrary sample rates
change the decoder's symbol clock; this app does not resample to a separate
10 MS/s demodulator. Narrowing the analog RF filter can remove useful carriers.

## Connections and formats

| Path | Behavior |
|---|---|
| UDP `127.0.0.1:52001` → B200 | Each datagram is an MSDU payload, up to 1500 bytes; a 24-byte MAC DATA header and FCS are added |
| B200 → UDP `127.0.0.1:51001` | Complete MPDU including the MAC header, without FCS, matching the original flowgraph's PHY→UDP connection |
| B200 → `ieee80211p_rx.pcap` | Frames with FCS and a Radiotap header, readable in Wireshark |

The configured PCAP is overwritten on each start. Use `--pcap different-name.pcap`
to keep captures under separate names. RX log lines report CFO and an SNR estimate;
these are not calibrated RSSI measurements.

To forward only the DATA payload to the output port, use `--rx-payload-only`.
In this mode, non-DATA and encrypted frames are saved to PCAP but are not
forwarded over UDP. Decryption, defragmentation and A-MSDU handling are not
implemented. None of these transformations takes place in the default mode.

The defaults are 5860 MHz, 10 MS/s and encoding 3 (QPSK 3/4, 9 Mbit/s on a
10 MHz channel). The source MAC is `04:e5:48:20:3b:c8`; destination and BSSID
are broadcast, as in the original file. The original `config.ini` did not
generate traffic in the connected chain: the actual input is UDP.

For simultaneous RX and TX, connect the RX antenna to **RX2** and the TX antenna
to **TX/RX**. The original flowgraph also selected TX/RX for reception; this
application defaults to RX2 to keep both paths available. For receive-only
operation, `--mode rx --rx-antenna TX/RX` can be used. The GUI now exposes
**RX port** (RX2 or TX/RX) and **TX port** (TX/RX only). RX connector changes
stop the RX stream, clear queued samples and reset synchronization before
restarting. TX/RX is the only supported B200 transmit connector.

```sh
./avvia.command --freq 5890000000 --encoding 0 --rx-gain 0.75 --tx-gain 0.5
./avvia.command --mode rx --pcap capture.pcap
./avvia.command --mode tx --tx-port 52001
./avvia.command --help
```

Gains are normalized to 0..1, as in the original USRP source/sink blocks.
The default digital amplitude (`--amplitude`) is 0.3, the RMS level of the
samples relative to DAC full scale (about −10.5 dBFS), separate from RF gain.
Bursts whose peak would exceed 0.95 are scaled down, so values above about
0.31 have no further effect; adjust output power with `tx_gain`. Each TX burst
has zero padding, and the UHD BURST_ACK is checked. Asynchronous errors and
timeouts stop the application with an error, without counting a successful TX.

Each complete padded waveform is submitted in one UHD send call with both
start-of-burst and end-of-burst set. UHD handles USB packet fragmentation and
places the end flag on the final fragment. This avoids a separate Python call
to terminate a burst after its samples have already been sent. A short send
is treated as an incomplete burst and stops TX instead of resending a remainder
whose burst boundary is uncertain.

### TX underflow troubleshooting

UHD event `0x2` is a TX underflow: an internal transmit buffer emptied. It does
not mean that the UDP input queue is full. NetlabRadio stops on this event and
does not count the affected burst as successful. The single-call burst submission
above removes one possible source of starvation; it does not guarantee that
underflows cannot occur due to host scheduling or transport limitations.

When testing, start with one UDP packet at a time, then a paced source (for
example, one packet every 10 ms). An unpaced localhost sender can consume CPU
and exceed the modem's processing capacity; UDP submissions are not proof of
RF transmissions. If underflow persists, try TX-only mode to isolate receive/
decode load, and check the USB connection and UHD diagnostics.

## PHY features

STF/LTF preamble, packet detection, coarse and fine CFO estimation, LTF-based
LS equalization, pilot-based phase and slope correction, L-SIG with parity,
scrambling/descrambling, K=7 convolutional coding and soft Viterbi decoding,
puncturing, interleaving, BPSK/QPSK/16-QAM/64-QAM, OFDM with FFT64 and CP16,
and CRC32 FCS. All eight legacy encodings from the flowgraph are supported.

| `--encoding` | Modulation | Code rate | Mbit/s at 10 MHz |
|---|---|---|---|
| 0 | BPSK | 1/2 | 3 |
| 1 | BPSK | 3/4 | 4.5 |
| 2 | QPSK | 1/2 | 6 |
| 3 | QPSK | 3/4 | 9 |
| 4 | 16-QAM | 1/2 | 12 |
| 5 | 16-QAM | 3/4 | 18 |
| 6 | 64-QAM | 2/3 | 24 |
| 7 | 64-QAM | 3/4 | 27 |

The sample rate presets are 5, 10 or 20 MS/s, with custom input also available; FFT/CP sizes remain unchanged and symbol
durations scale accordingly. 802.11p corresponds to 10 MS/s. TX and RX share one
center frequency. Implemented equalizers are LS, decision-directed LMS
(alpha 0.5), pilot-based Linear Comb (alpha 0.2) and STA (alpha 0.5, beta 2),
following the formulas in the supplied sources. Synchronization and pilot-based
phase/slope correction remain those of the Python modem: no bit-for-bit numerical
equivalence of the complete GNU Radio receiver is claimed.
Gqrx and the fosphor GPU display are not included; neither appears in the supplied
flowgraph's GUI.

## Validation status and limitations

This is a new modem implementation, not an already qualified replacement for
gr-ieee802-11. The internal test compares this implementation's TX and RX; that
alone does not demonstrate interoperability with an external radio.
Regression tests additionally cover FCS errors, consecutive packets, interrupted
captures, PCAP output, and comparison of encoding functions with the supplied
C++ sources.

No B200 was detected in the development environment, so USB streaming, RF
transmission, sensitivity and interoperability with RSUs/OBUs have not been
validated. An interoperability test must check both directions against an
independent device, initially at encoding 0 and with low traffic.

The Traffic Generator now defaults to **Repeatable IQ (RAM)**: prepare a
scenario from the existing stations/profiles, then repeat its frozen IQ using
one continuous, hardware-timed UHD burst. Playback stays in RAM; optional
**Save scenario… / Load scenario…** preserve the exact IQ in a `.n80211s` file
for later sessions. The default 512 MiB scenario budget is editable in the GUI
or with `--traffic-ram-mib`. A bounded queue renders silence from sample indices. Failed/underflowed runs
are invalidated. See [repeatable IQ mode](TRAFFIC_GENERATOR.md#repeatable-iq-mode)
for memory limits, counters, API and the distinction between software tests
and pending RF validation on a B200. Live per-frame TX remains available.

CSMA/CA, CCA, ACK/SIFS, MAC retransmissions and DCC are not implemented; the
supplied flowgraph did not implement these protocols either. This application
is not equivalent to a kernel OCB Wi-Fi interface. HT/VHT/HE PHYs and LDPC are
not implemented.

The Python decoder takes much longer than packet airtime. The application reads
the radio in a separate thread, uses a bounded IQ queue, and reports overflows
and dropped blocks. After every discontinuity, it restarts synchronization
without concatenating non-contiguous samples. Numba helps the decoder but does
not guarantee real-time operation at full load. JIT performance has not been
measured when Numba is unavailable in the test environment.
PCAP timestamps come from the UHD clock initialized to host time: they are
neither GNSS/PPS synchronization nor a validated basis for latency measurements.

## Tests

```sh
./avvia.command --self-test
.venv/bin/python -m unittest discover -s tests -v
```

Python >=3.10. `test_reference.py` optionally uses clang++ or g++ and the
`../gr-ieee802-11` sources to verify encoding without linking GNU Radio.
The ABI test requires UHD headers and a C compiler (Homebrew on macOS or the
Linux development package).

Protocol tables and conventions derived from bastibl/gr-ieee802-11, copyright
Bastian Bloessl, GPL-3.0-or-later. The standalone implementation is distributed
under GPL-3.0-or-later; see LICENSE.
