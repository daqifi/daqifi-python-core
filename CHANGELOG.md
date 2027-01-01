# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project
aims to follow [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added
- `daqifi-mqtt` sends the values of a board on USB to an MQTT broker, for Home
  Assistant, Node-RED and other programs ([docs/mqtt.md](docs/mqtt.md)). It needs
  `pip install "daqifi[mqtt]"`.
- Three notebooks in `examples/notebooks` (read a voltage, record to a CSV
  file, plot a signal), and `examples/simulated_board.py`, a simulated
  Nyquist 1 to try them without a board on Linux and macOS.
- The package tells type checkers about its type hints (`py.typed`).

### Fixed
- `NyquistDevice.firmware_version` and the `firmware_version` of a device that
  `DeviceFinder` found are the version of the firmware (`3.10.0`). They were the
  last field of `*IDN?`, which is `01-02` in every version. That field is still
  returned when the device does not answer `SYSInfoPB?`.
- A ProtoBuf stream (`create_stream(..., format=0)`) has the device's own sample
  times, as JSON and CSV streams do. The time was the one at which the computer
  read the sample, so several samples had the same time. `Sample.units` is now
  set for these samples too: `"raw"`, or `"volts"` when the device sent volts.
- `DaqifiDeviceFactory.connect_serial` opens a virtual serial port (a pty, socat),
  which has no DTR and RTS lines.

## [0.3.0] - 2026-12-30

Upgrade before Nyquist firmware v3.10.0. With 0.2.0, a device that refuses an
SD log start still looks as if it is recording, and `format_sd_card` leaves SD
storage on, so v3.10.0 then refuses the next stream over WiFi. Both are fixed
here (#303). `NyquistDevice.connect()` also handles a board that a previous
client left running: it no longer writes its setup into a running stream, and
it stops a session only when told to (#299, #311). Over WiFi on v3.10.0,
`start_streaming()` raises when SD storage is on instead of reporting a stream
the firmware refused (#300). Short stream frames no longer put readings on the
wrong channel (#308), a stream no longer loses its first sample to the status
reply's line end (#335), and a network apply can no longer switch WiFi off
(#321).

### Behaviour changes
- **Windows: the newer API's serial transport uses a 50 ms read timeout
  after open, instead of 500 ms** (#326). On Windows a read for more bytes
  than have arrived returns only when its timeout runs out, so a slow
  `DaqifiStreamingDevice` stream could arrive in lumps of up to that long.
  If your code reads `SerialStreamTransport.stream` itself, a read there
  now returns after at most 50 ms with what has arrived, possibly fewer
  bytes or none. `NyquistDevice`, other platforms and TCP are unchanged.
- **`NyquistDevice.connect()` never stops a session on its own** (#299).
  This reverses the default of an earlier, never-released revision of this
  change, where `stop_running=None` stopped a stream left pouring into the
  port (and with it any SD recording on USB+SD). (0.2.0 did not stop one
  either, but it did not look: it wrote its setup commands into the
  stream.) Now, with the default (`None`) or `False`, a stream pouring
  into the port makes `connect()` raise the new `StreamRunningError` ("a
  stream is running on <port>; pass stop_running=True to stop it (this
  library wrote nothing to the port)") before it writes a single byte; the
  port is released and the stream left
  running. A quiet port connects and reports what runs: an SD-only
  recording or a stream to another transport gives `session_active`
  `True`, and `stop_session()` ends it when the caller decides to. Only
  `stop_running=True` stops: it sends `SYSTem:STReam:STOP`, needs 2.5 s of
  silence after it (within 8.5 s, the firmware's 5 s SD close plus margin)
  and a read of the state showing no session, and
  raises `ConnectionError` if any of the three fails.
  How the port is read. A query is written only to a port proven silent
  for longer than one stream frame period, so no reply is read out of bytes
  a stream may share, and nothing heard unasked is parsed. Timing contract:
  the firmware writes nothing to USB unasked and its slowest stream is 1 Hz
  (firmware source); from that it is inferred, not measured on hardware,
  that a port silent for longer than a second carries no stream.
  `connect()` first listens 1.2 s without writing (`SESSION_QUIET_S` 0.3 s
  + `VERIFY_GUARD_S` 0.9 s; the guard also catches replies to a `verify`
  callback still in flight). If anything is heard, it listens on until
  2.5 s of silence (`SESSION_PROVE_S`: a leftover) or until the bytes come
  back after a 0.3 s gap or never pause for 1.5 s (a stream to this port, a
  1 Hz one included). On a proven port the state is read with one
  stream-safe compound query, `*IDN?;:STATus:OPERation:CONDition?`, and,
  while measuring, `SYSTem:STReam:INTerface?`, both before
  `SYSTem:ECHO -1`. The state's reply must be one CRLF-terminated line
  `DAQiFi,<model>,<serial>,<rev>;<condition>` carrying the serial the
  connection's first such reply gave (case ignored), after at most one
  echo of the query and prompts, and followed by nothing but a bare
  prompt (the shape read on hardware). A late reply to any other query, a
  split tail or an echo cannot have that shape, so it is never read as the
  condition. Any other byte in a reply window (or in the 0.1 s after the
  reply line) makes the read unknown: `session_condition` and
  `session_active` are then `None`, not idle; so does a receive error
  while the port is listened to. A query whose reply does not come stays
  owed; no other query is written until a whole line answering it arrives, and then the
  port must be silent 2.5 s again. Added latency: 1.2 s on every connect (0.9 s more than
  before); up to 4 s more when bytes were heard; 2.5 s per stop and per
  reply that times out. With a stream to this port named by the state (or
  measuring with its interface unknown), only `*IDN?` is read, from a clean
  reply window, and the echo setter and the metadata query wait for
  `stop_session()`. Any error a probe query, a refusal (`**ERROR`,
  `-113,"..."` or unquoted `-113,...`, matched or late), a refused first
  `*IDN?` (matched late, or its reply lost entirely, also when the session
  defers the setup), bytes heard unasked or a `verify` callback's own
  query (whether or not the callback read the reply) may have queued is
  popped before `connect()` returns. Any error the pop clears is kept,
  oldest first, in the new `NyquistDevice.probe_errors_cleared` and logged
  at WARNING, except in the cases listed under Added. A `stop_session()`
  that cannot confirm its stop, or
  fails or is interrupted while sending it, leaves `session_active`
  `None`; it forgets the cached SD file sizes on every exit, a raise
  included. The identity is always a whole
  `DAQiFi,<model>,<serial>,<version>` line whose terminator was received.
  Residuals: a reply to `verify` more than 1.2 s late can be read as the
  interface, so a stream to another transport is taken for one to this
  port and the setup waits for `stop_session()` (it is never read as the
  condition), and two parts of one such reply more than 0.3 s
  apart read as a stream (`connect()` raises `StreamRunningError`, nothing
  is stopped); after an anomaly while a reply is owed, or a probe reply
  that never comes, that connection reads the state, the identity and a
  stop's confirmation as unknown until it is connected again; a plain
  query's reply landing in the state's reply window makes a stop that
  worked read as unconfirmed (it never confirms one); with
  `stop_running=True` on a pouring port, the confirm's own reply gives the
  serial it is held to.
  `DaqifiStreamingDevice` sends `SYSTem:STReam:STOP` before the echo setter
  instead of after it. Discovery probes are unchanged.
  Known limitations (accepted), each only under its precondition:
  - A query of the state's shape (`*IDN?;:...`) that the caller sends
    itself, through `verify` or `send_query`, and that is answered late
    can be taken as the state: a recording then reads as idle, or an
    ignored STOP as confirmed.
  - An I/O error (EIO) while a stop's confirmation is read, then that
    reply arriving late and a session restarted elsewhere, can make a
    retried `stop_session()` confirm a stop that did not happen.
  - A state reply more than about 18 s late can be read as the identity
    (`firmware_version` then ends in `;<condition>`).
  - `SYSTem:ERRor?` replies more than about 1.1 s late, during the pop at
    the end of `connect()`, can make the next setter the board refused
    read as a success.
  - A `verify` refusal that arrives after `connect()` has returned
    (measured: 3.0 s after `verify` returned, on an idle board) is not
    popped, and the next setter's error check reads it. `connect()`
    cannot pop an error whose reply has not arrived.
- `DaqifiStreamingDevice.start_sd_card_logging` now RAISES when the device
  refuses the start, instead of returning as if logging had begun. It clears
  the error queue first with `*CLS` (which also clears the event status
  registers), then reads `SYSTem:ERRor?` after `SD:FILE` and after
  `START` (a 10 s wait, `_SD_START_ERROR_REPLY_TIMEOUT_MS`, which outlasts the
  manifest scan firmware daqifi/daqifi-nyquist-firmware#1124 runs before it
  answers START). A queued error raises `SdCardLoggingRefusedException` naming
  the step; a refused `SD:FILE` never reaches `START`. No answer at all raises
  `SdCardOperationException` (start unconfirmed). Either way LAN is restored
  and the session is not marked as logging. It also checks the queue after
  the remaining configuration (before `START`), so an error read after
  `START` is `START`'s own. After `START` has gone out, a failure other than
  a device refusal sends `STOP` before the rollback (the recording may be
  running). On any failure the stream interface and protobuf format are put
  back, as `stop_sd_card_logging` does, and cached SD file sizes are dropped
  once `START` is sent. If this session is streaming when it is called, the
  stream is stopped first. An idle start's commands are otherwise unchanged
  (#286).
- `DaqifiStreamingDevice.format_sd_card` now waits until the device has
  finished formatting, then turns SD storage off and checks that the device
  did it (#237, #293). It used to return at once; the device refuses
  `SD:ENAble 0` during a format, so SD storage stayed on and the refusal went
  unnoticed.
  Firmware with daqifi/daqifi-nyquist-firmware#1529 refuses a stream over
  WiFi while SD storage is on. The wait grows with the card (about 13 s for
  32 GB, 94 s for 256 GB) and ends after 10 minutes at most, or after 60 s
  without an answer. A refused, failed, unfinished or
  unanswered format, or one whose result was lost, now raises
  `SdCardOperationException`, and a missing card `SdCardNotPresentException`.
  It still stops a running stream and doesn't
  resume it. The call takes the device's exchange lock for the whole wait, so
  other queries on the same device wait too. Not changed:
  `NyquistDevice.sd_format()`, where the caller turns SD on and off.
- `NyquistDevice.connect()` releases its port on ANY exception, interrupts
  included (`KeyboardInterrupt`, `SystemExit`), and re-raises it unchanged
  (#289, #291). An interrupt in the echo-disable, the `*IDN?`, channel setup or
  the metadata query used to leave the port open and exclusively held, with no
  device returned to close it. On an interrupt the port is closed without
  writing `SYSTem:ECHO 1`. `SerialInterface.open()` releases the same way.
  Ordinary failures are unchanged: `close()`, then `ConnectionError`.

### Added
- `NyquistDevice.connect(..., stop_running=None)`: `True` stops a session the
  board is already running and confirms the stop; the default and `False`
  never stop one (#299).
- `StreamRunningError` (a `ConnectionError`): `connect()` found a stream
  pouring into the port and wrote nothing to it (#299).
- `NyquistDevice.session_active`, `session_condition` and
  `session_stopped_at_connect` report what was running at connect, and
  `NyquistDevice.stop_session()` ends it and confirms the stop (#299).
- `SdCardFileInfo.path` is the file as the device lists it, with its folders
  (#287, #297). On `DaqifiStreamingDevice`, `download_sd_card_file` and
  `download_sd_card_file_to_temp` accept it, so files in the numbered folders
  (`P001`, ...) of a full SD directory can be downloaded. It has to be exactly a
  path from the last listing on this connection, and the device must have
  reported firmware v3.8.0 or later on this connection; any other name with a
  folder raises `ValueError`, as before, and the message says what is missing.
- Protobuf fields 76 and 77 from the firmware's `DaqifiOutMessage.proto`:
  `analog_in_data_mask` (which enabled channels a short stream frame holds)
  and `digital_port_logged` (the SD header's digital-port flag; reading it in
  the SD log reader is #290). A `DaqifiStreamingDevice` message handler can
  now read the mask (#308).
- `StreamManager.short_frames_dropped` (and on `AsyncStreamManager`): the
  protobuf frames this session dropped because their channels cannot be
  told; reset by `start()` (#308).
- `SdCardLogSession.rows_skipped`: the protobuf samples whose analog values
  the SD log reader left out because their channels cannot be told, counted
  as `samples` is iterated (#308).
- `NyquistDevice.probe_errors_cleared` (#311): the board errors this
  connection's own probes popped from the error queue, oldest first, as
  `SYSTem:ERRor?` replies (each also logged at WARNING). `connect()` clears
  the queue after a probe or a `verify` callback that may have queued an
  error; an older error it clears with it is reported here. That covers
  the pops `connect()` makes (the probe's own, a late-matched probe reply,
  and its final queue-clear), except a pop whose reply arrives with an
  unexpected line ahead of it, so it cannot be told apart, one in the final
  queue-clear (which does not wait) whose reply is more than about 1.1 s
  late, and one whose reply arrives only after `connect()` has returned.
  Such an error is not recorded or logged: it goes unseen, as before. Each pop is
  recorded where its reply is recognised, so a stray byte after it, or a
  failure later in the same queue-clear, does not lose it, and the
  queue-clear's replies are recorded in the same shape as the probe's. A
  probe pop whose reply misses its 1 s window and then lands while the echo
  setter runs is recorded whole, not discarded, even when it arrives in two
  pieces either side of the window or the setter's read, so it no longer
  stays owed and stalls every later command. The exception is a reply landing
  in the about 20 ms between the setter's last read and its input reset: it
  is discarded unrecorded and stays owed. One that lands after that is read and
  recorded by the next plain command's or SD download's wait for it (up
  to about 6 s). A metadata refresh does not wait for it: from about
  1.3 s late, the reply can land in the refresh, which can fail; the error
  is then not recorded and the reply stays owed (see Known issues, #337).
  Before, a late reply could land inside a file `sd_get_file()` or
  `sd_get_file_binary()` downloaded, for example right after a
  `stop_session()` that could not confirm its stop. A plain write waits for an owed
  pop reply only once: after one 6 s wait has timed out, later writes
  don't wait for the same reply again, and it stays owed so a later reader
  that sees it (such as `stop_session()`) still records it. Each later
  write, and each SD download, still reads once what has already arrived
  (and up to 0.25 s more while the start of a reply waits for its line
  end), so a reply that came in the meantime is recorded there, not read
  into that command's reply or the downloaded file. A port that fails
  during an SD download's wait raises `RuntimeError`, as `send_command()`
  does. A pop whose
  reply never comes therefore costs, measured on a test double, about 9 s
  in `connect()` after a `verify` callback (before: about 2 s, with no pop,
  and the next setter's error check read the refusal) and about 10 s after
  a leftover prompt (before: about 16 s, and every later command about
  14 s). A reply that comes 7.5 s or more late and arrives while a later
  command is already reading its own reply is consumed unrecorded by that
  command, and inside an SD download it ends up in the file (#320). After
  that, after a reply discarded in the echo setter's input reset, or when a
  reply never comes, `stop_session()` raises
  after about 14.5 s although the board stopped, until the device is
  disconnected and connected again. A port that never answers at all (a wrong port) fails after
  about 33 s (before: about 27 s), because the identity read's own pop
  waits for its reply first.
- `SerialInterface.release()`: close the port without writing to it (#291).
- `overwrite=False` on `start_sd_card_logging`, `set_sd_logging_file_name`
  and `NyquistDevice.sd_set_logging`. `True` sends
  `SYSTem:STORage:SD:FILE "<name>",1`, the overwrite grant that firmware #1124
  requires before a log may replace a file already on the card. Firmware
  without #1124 answers the grant with -108, which `start_sd_card_logging`
  and `NyquistDevice.sd_set_logging` raise at `SD:FILE`;
  `set_sd_logging_file_name` only sends it, so the -108 stays in the error
  queue.
  The .NET counterpart is daqifi/daqifi-core#1086 (#286).
- `SdCardLoggingRefusedException` (a `SdCardOperationException`), with `step`
  (`"SD:FILE"`, `"configuration"` or `"START"`) (#286).
- `execute_text_command(..., *, until=None)`: when given, the capture returns
  as soon as `until(lines)` is true, otherwise when `response_timeout_ms` runs
  out, regardless of quiet gaps. The default is unchanged (#286).

### Fixed
- **A stream's first sample is no longer lost to the line end after the
  status reply (#335).** The firmware ends the `SYSInfoPB?` reply with CRLF,
  and that CRLF stayed in the protobuf parser's buffer after connect. When
  the stream started, the parser could read the CRLF plus the start of the
  first frame as a timestamp-0 message, which is dropped: on a board, about
  1 stream in 10 lost its first sample. A CRLF at a frame boundary is now
  noise, taken before the frame length is read, so it makes no difference
  whether it arrives alone or in the same read as the first frame. No real
  DAQiFi frame can start with those two bytes; a test derived from the
  message schema pins that.
- **`ProtobufMessageParser` takes `line_end_is_noise` (default `False`)**,
  the option behind the fix above. Every parser the library builds turns it
  on. It is off by default because it depends on the DAQiFi message schema:
  a parser built for another schema behaves exactly as before.
- **`apply_network_configuration()` sends `SYSTem:COMMunicate:LAN:ENAbled 1`
  right before `LAN:APPLY` (#321)**, as `update_network_configuration()` and
  daqifi-core already do. Over USB an SD operation sends `ENAbled 0` and
  restores it only afterwards (not at all if the connection drops first),
  and a recording leaves it at 0 until `stop_sd_card_logging()`. On firmware
  after v3.10.0 that honours the flag (daqifi-nyquist-firmware#945), an apply at
  `ENAbled 0` would switch the WiFi radio off instead of applying the
  settings. The setter is accepted by every firmware since v3.0.0b0. A
  `LAN:ENAbled 0` staged by hand is therefore overridden: to apply one,
  send `SYSTem:COMMunicate:LAN:APPLY` as a raw command.
- **`apply_network_configuration()` raises `RuntimeError` while a stream
  runs over USB (#321)**, an SD recording included, before sending
  anything. On firmware before v3.10.0, which has no mid-stream command
  gate, the apply would restart the WiFi module mid-stream; v3.10.0 and
  later refuse `LAN:ENAbled` and `LAN:APPLY` mid-stream anyway (-221).
  This is new for a plain USB stream too: before, the apply went out.
  The refusal follows the streaming flag, which outlives a reconnect as the
  stream does and is cleared by a stop (`stop_streaming()`,
  `stop_sd_card_logging()`, or `initialize()`, which sends STOP first). A
  stream the board refused or ended on its own therefore needs one
  `stop_streaming()` (harmless on an idle board) before the apply.
  `update_network_configuration()` is unchanged: it stops a running
  stream first.
- **A short protobuf frame no longer puts SD log readings on the wrong
  channel when its channels can be told, and is no longer dropped silently
  from a live stream** (#308). (When they cannot be told, see below: a log
  from firmware before 3.10.0 needs `analog_channels`.)
  Firmware leaves an enabled channel out of a frame when it has no valid
  sample that tick, and from v3.10.0 says which enabled channels the frame
  holds (`analog_in_data_mask`, field 76: bit j is the j-th enabled channel,
  not channel j).
  - The protobuf SD log reader read a short frame's values by position, so
    each value after the missing channel landed on the next channel, with
    that channel's calibration, and nothing said so. With a mask that fits,
    each value now goes to its own channel
    (`SdCardParseOptions.analog_channels[position]`, or the position when
    nothing names the channels, as a full frame's). A short frame it cannot
    place (no mask and fewer values than `analog_channels`, or a mask that
    does not fit) has its analog values left out: its digital value is
    kept, a frame with nothing else yields no entry, the clock still
    advances, `SdCardLogSession.rows_skipped` counts it and the parse warns
    once. The warning also gives the counts, since an `analog_channels`
    list longer than the log's frames makes every frame look short. An
    empty `analog_channels` names nothing, as in daqifi-core, and the parse
    warns once that it was empty.
    Without `analog_channels` and without a mask, a frame cannot be told
    short and is read by position, as before. Firmware before 3.10.0
    writes neither the mask nor the header's channel list, so for its logs
    pass `analog_channels` to catch short frames: it is the only source of
    the channel count. For a masked short frame in a log
    whose channels nothing names, `SdCardLogEntry.analog_channels` gives
    the values' enabled-channel positions, not channel numbers.
  - `StreamManager` (behind `NyquistDevice` streaming) dropped every short
    frame with no counter and no log. A frame with a mask that fits now
    gives a `Sample` with only the channels it holds (`sample[ch]` reads
    NaN for the absent one, never 0 or the last value). A frame it still
    cannot place is dropped, counted in `short_frames_dropped` and logged
    once per session.
  This matches daqifi-core (daqifi/daqifi-core#1272), except that
  daqifi-core reads an unmasked short live frame by position after the
  start of a stream, and python-core drops and counts it.
- **`start_streaming()` over WiFi no longer reports streaming when SD storage
  is on** (#300). Firmware v3.10.0 refuses a stream START over WiFi while SD
  storage is on: it answers -221 and only queues it, so the call returned,
  `is_streaming` read `True` and no frames arrived. On firmware v3.10.0 or
  later, `DaqifiStreamingDevice.start_streaming()` over WiFi now reads
  `SYSTem:STORage:SD:ENAble?` on the idle connection first. If SD storage is
  on, it raises `ConfigurationError` and sends no START. Turn SD storage off or
  stream over USB. This catches #300's known cause only: other START refusals
  over WiFi are not detected yet, because reading a reply after a START that
  succeeded would share the link with the stream. USB, older or unknown
  firmware, and a second START on a connection that already sent one are not
  checked; a START from an earlier connection does not count. An unanswered
  query lets the START go ahead as before.

### Works with firmware
Nyquist firmware v3.10.0. Older firmware still works, with gaps: SD file
operations over WiFi need v3.7.0 or later, downloads by listed path need
v3.8.0 or later, and `overwrite=True` needs v3.10.0
(daqifi/daqifi-nyquist-firmware#1124). No minimum firmware is enforced.

### Known issues
- The known issues listed under 0.2.0 still apply: the SD download
  head-of-file framing loss (#260), a download after a timed-out one returning
  the previous file's bytes (#268), and the settings erase on a firmware update
  with an older bootloader.
- A protobuf SD log from firmware before v3.10.0 carries neither the
  short-frame mask nor the header's channel list, so its short frames can only
  be caught when `SdCardParseOptions.analog_channels` is passed. Without it,
  such a frame is read by position, as in 0.2.0 and daqifi-core (#308, see
  Fixed).
- `start_streaming()` over WiFi does not yet detect a START the firmware
  refuses for a reason other than SD storage being on (that case raises now,
  see Fixed): the call returns and `is_streaming` reads `True` (#300).
- During `stop_session()`, the reply to its own `SYSTem:ERRor?` pop, if it
  comes from about 1.3 s late, can land in the metadata refresh it runs
  after the stop. The refresh can fail, the board error that reply carries
  is not recorded, and the reply stays owed, so later `stop_session()` calls
  raise until the device is connected again (#337).
- A `SYSTem:ERRor?` reply 7.5 s or more late, arriving after the one wait
  for it was given up, is read as a later command's reply, or ends up in an
  SD download's file (#320).
- Accepted timing limits of the #299 connect, each needing a reply later
  than the firmware normally sends one, or a caller's own query shaped like
  the state read:
  - A `verify` callback that sends a compound query shaped like the state
    read can make an SD recording read as idle.
  - A caller's own `send_query` of such a query, answered more than about
    3.7 s late, can make an immediate `stop_session()` confirm a STOP the
    device ignored.
  - A receive error on the stop's confirm read, then a reply about 2.7 s
    late, then a session restarted elsewhere, can make a retried
    `stop_session()` confirm falsely.
  - A state reply more than 18 s late (the firmware holds one 5 s at most)
    is read as the identity and garbles `firmware_version`.
  - With `SYSTem:ERRor?` replies more than about 1.1 s late, `connect()`'s
    error-queue drain can make a later refused setter read as success.
  - A refusal of a `verify` callback's own query that arrives after
    `connect()` has returned (about 3 s after `verify` returned) is read by
    the next setter's error check as that setter's refusal (#311).

## [0.2.0] - 2026-11-19

The first tagged release. Everything since the 0.1.0 development version,
which was never tagged.

### Behaviour changes
- A serial `SerialInterface.open()` now FAILS on a port that will not take
  output, instead of hanging. After writing its echo-disable command it waits
  at most 1 s (`open_drain_timeout`) for the output queue to empty; a port
  that misses that, raises an I/O error while draining, or has no
  `out_waiting` is refused and released, and `connect()` raises
  `SerialPortConnectError` with the original error as `__cause__`. A failed
  echo-disable write is still tolerated, as before (#262, #267).
- Every serial send now RAISES after 5 s (`send_drain_timeout`) if the
  device stops taking bytes, instead of blocking the calling thread forever
  with no exception. `send_command` and `query_binary` raise `RuntimeError`,
  stream start raises `CommandError`, and `sd_get_file`,
  `sd_get_file_binary` and a serial `DaqifiDevice` send raise
  `serial.SerialTimeoutException` (or the raw `OSError` if the port died
  mid-drain). No serial send calls `flush()` any more. A healthy port is
  unaffected; its queue drains in milliseconds (#263, #267).
- `SerialInterface.close()` (and so `NyquistDevice.disconnect()`) no longer
  hangs on a device that stopped draining. It waits at most 20 s
  (`close_drain_timeout`), always releases the port, and returns `False`
  with the cause in `last_close_error` instead of raising (#259, #261).
- `NyquistDevice.sd_get_file()` and `sd_get_file_binary()` return the
  file's bytes as sent. They used to delete every occurrence of the GET
  command, the `DAQIFI>` prompt and the end marker anywhere in the file,
  drop everything before a `DAQIFI>` in the first 200 bytes, and `.strip()`
  leading and trailing whitespace. Now only the echoed command and prompt
  at the very head are removed, and only when a prompt proves they are
  framing. They no longer raise `SdCardTransferErrorException`: a transfer
  the device aborts times out instead, and a file containing
  `__END_OF_FILE__` still ends there. See Known issues for the one head
  shape that is still stripped (#154, #206 item 5, #257).
- `NyquistDevice.sd_get_file_size()` returns 0 (unknown) instead of a stale
  cached size after `sd_enable`, `sd_set_logging`, `sd_delete_file`,
  `sd_format`, `sd_benchmark` or `disconnect`. Each of those can change or
  invalidate what is on the card, so a size cached before it no longer
  describes the file (#257).
- `send()` now WAITS while another flow holds the device (see Changed), and
  can raise `ExchangeTimeoutError` instead of returning (#238, #251).

### Added
- `NyquistDevice.connect(..., verify=callable)` runs `callable(port)` on the
  freshly opened port BEFORE the library writes anything to it, on the same
  handle the library then uses, so checking which board is on a path (for
  example with `*IDN?`) no longer changes that board first. A falsy result
  raises `DeviceVerificationError` (in `daqifi.exceptions`) and an exception
  from the callable is re-raised unchanged; either way the port is closed
  with nothing written. A cancellation wins over a truthy verdict (#259,
  #261).
- `SerialInterface.open_drain_timeout` (1 s), `send_drain_timeout` (5 s),
  `close_drain_timeout` (20 s) and `last_close_error` (#261, #267).
- `ExchangeTimeoutError`: a `send()` could not get exclusive use of the
  device, and the command was NOT sent -- from an ordinary thread after
  `send_exchange_wait_s` (60 s by default, settable per device), or at once
  from the message-received callback thread while another flow holds the
  device (#238, #251).
- `update_wifi_module(..., skip_version_check=True)` flashes the WiFi module
  even when it already reports the latest published version. Mirrors
  `skipVersionCheck` on the C# `UpdateWifiModuleAsync`. Without it an
  up-to-date module cannot be reflashed at all, so the WiFi update path cannot
  be exercised on a bench whose boards are already current. It overrides the
  version check only — every other refusal on the path still applies (#190).
- `DaqifiDevice.delivery_fault` and `DeliveryFaultError`: why this
  connection can no longer be trusted to have received what it was told --
  today, a message consumer that could not be restarted after a text
  exchange, so nothing is reading the stream. `start_streaming()` raises it
  instead of reporting success, `is_streaming` reads False, and a successful
  `connect()` clears it (#238).
- `DaqifiDevice.run_exclusive(fn)` runs `fn()` as one exchange, so a
  sequence of commands cannot be interleaved with another thread's `send()`
  or text exchange — including a configure-then-query sequence or an SD
  listing, since holding the exchange lock is the whole permission to nest
  an exchange. Re-entrant for a thread already inside an exchange on that
  device; refused on the message-received callback thread, and inside a
  text capture (from a `setup_action`), which is the nesting that would
  pause an already-paused consumer or move the SPI bus under a live
  reader (#225).
- `execute_text_command(..., max_total_ms=...)` caps the whole capture;
  without it a device that keeps sending lines keeps the capture going
  (#190).
- `CONTRIBUTING.md`, `SECURITY.md` and this changelog.
- `pyproject.toml` declaring the PEP 517 build backend and the pytest
  configuration (#155).
- `HidLibraryTransport.connect(..., device_path=...)` opens exactly the
  enumerated device; `SerialStreamTransport.port_name` (#161).
- `SdCardLogEntry.analog_channels` names the channel of each analog value;
  `SdCardParseOptions.analog_channels` gives a protobuf log's channels,
  which the log doesn't record (#194).
- PIC32 updates verify the flash: `VERIFYING` reads each programmed region's
  CRC back from the bootloader (`READ_CRC`) and compares it with the image's.
  `Pic32BootloaderProtocol.compute_crc_regions`, `create_read_crc_message`
  and `decode_read_crc_response`, and `FlashCrcRegion` (#198).
- A PIC32 update that fails (or is canceled) while erasing, programming or
  verifying re-erases the flash: new states `FirmwareUpdateState.CLEANING_UP`
  and `RECOVERED` (#198).
- `CsvExportOptions.relative_time_decimals` (0–7, default 3) sets the
  relative-time resolution (#195).
- `TimestampProcessor.set_timestamp_frequency(device_id, hz)` and
  `get_tick_period(device_id)`: a device's reported `timestamp_freq` sets
  its tick period instead of the fixed 20 ns (#204).
- `StreamManager`/`AsyncStreamManager`/`NyquistDevice.create_stream(...,
  integer_units=...)` and `Sample.units` for live JSON/CSV streams (#222).
- `TcpStreamTransport(..., local_interface=...)` and
  `DaqifiDeviceFactory.connect_tcp(..., local_interface=...)` bind the TCP
  connection to a local IP as its source address; `connect_from_device_info`
  passes the discovering NIC's IP. This doesn't select the outgoing NIC: on
  Linux the routing table still picks the route (#196).
- Typed errors (#201): `DeviceNotConnectedError` (a `RuntimeError`, as the
  not-connected guards raised before; `is_shutting_down` when a disconnect
  cut a send off) and `SerialPortConnectError` with `reason`
  (`SerialPortConnectFailure`: not found, in use, access denied, unknown;
  also a `serial.SerialException`). `SerialInterface.last_open_error` keeps
  why `open()` failed.
- SD card listing, download, delete and format work over WiFi on firmware
  v3.7.0 and later (the firmware routes the SD reply back over the TCP
  connection), keeping the LAN interface up; older or unknown firmware is
  refused with `FeatureNotSupportedError`. SD logging stays USB-only.
  `start_sd_card_logging` returns the log file name (#200).

### Changed
- `send()` is serialized against text exchanges: while another flow runs
  one (`execute_text_command`, `drain_errors`, `run_exclusive`, an SD
  listing or download) it WAITS, so the command lands after that exchange
  rather than in the middle of it, where the exchange could read its reply
  as its own. Returning means the bytes are on the wire. The wait is
  bounded: from an ordinary thread by `send_exchange_wait_s` (60 s by
  default -- a caller's-patience bound, so a send during a long SD download
  or format raises unless it is raised), and from the message-received
  callback thread it does not wait at all, raising `ExchangeTimeoutError` if
  the device is held. The thread that owns the exchange is exempt (its
  `setup_action` is what sends). A send that took the lock re-checks the
  connection after acquiring, so it no longer puts its command on a link
  the exchange ahead of it lost (which left the device `Lost` and
  `Streaming` at once) (#225, #238, #251).
- `StreamMessageConsumer.start()` waits up to
  `STALE_READER_GRACE_MS` (1 s) for a stopped-but-not-yet-exited reader
  instead of refusing at once. A reader asked to stop while it is inside a
  message-received callback cannot exit until that callback returns, and
  refusing in that window turned a momentary overlap into a permanently
  dead pipeline. A reader that outlasts the grace is still refused
  (#238; mirrors daqifi-core#383).
- A status event is never delivered while the exchange lock is held: a
  subscriber can hand recovery to another thread and wait for it, and that
  thread's `send()` or exchange needs the lock the subscriber's own caller
  cannot release until the subscriber returns. Events raised under the lock
  are queued and delivered by whichever frame releases it (#225).
- The hardware-free test run (`pytest tests --ignore=tests/integration/hardware`)
  no longer probes serial ports: the device smoke test moved under
  `tests/integration/hardware`, and a layout test keeps any test that needs a
  board out of the hardware-free path. The download-service tests now drive
  `GitHubFirmwareDownloadService` itself (#205).
- A PIC32 update now refuses to start while more than one DAQiFi board is
  connected over USB (application serial ports with 04D8:F794, plus boards
  already in bootloader mode), and says to disconnect the others; it also
  refuses when serial ports can't be listed. With one board it goes ahead. A board plugged in during the update is not caught.
  New options `application_vendor_id` / `application_product_id` (#161).
- `python_requires` raised to `>=3.9`, forced by the protobuf runtime floor
  of the generated bindings (#155).
- `requirements.txt` now lists the full runtime set (pyserial, protobuf,
  ifaddr), matching `install_requires` (#155).
- `StreamManager.read()`'s `timeout` is the total for all samples, not per
  sample; its default allows twice the samples' duration at the configured
  rate plus 1 s. `read_all(duration)` collects for `duration` seconds and
  returns just those samples, even on a stalled stream. The stream buffer
  keeps the newest `buffer_size` samples (default 100,000; `None` for
  unbounded). A channel absent from a `Sample` reads NaN, not 0.0 (#199).
- python-core opens serial ports exclusively (`exclusive=True`: an advisory
  `flock` on POSIX; Windows COM ports already were), in `SerialInterface`,
  `SerialStreamTransport` and serial discovery. A second python-core open of
  a port in use now fails instead of sharing it. Clients that don't take the
  lock (a terminal program, a raw file descriptor) can still share a port on
  POSIX (#196).
- `DeviceUnresponsiveError` is now also a `TimeoutError`, and
  `DaqifiDevice.initialize()` refuses a non-positive `response_timeout_s`
  with `ValueError` (#201).
- `ConnectionRetryOptions` rejects invalid values when set: fewer than one
  attempt, negative delays, a backoff multiplier below 1, a connection
  timeout under 1 ms (#201).

### Removed
- `CompositeMessageParser`, and the content heuristics it routed on
  (`_detect_message_type` and friends). On a length-prefixed protocol a
  printable byte is also a valid length or field tag, so no byte-level rule
  could tell text from the start of a binary frame: two audit rounds of
  attempts each either ate a partial frame or starved complete text. No
  production code used it — the device already picks its parser by the mode
  it is in — and every caller wanted the protobuf parser it now names
  directly (#204 item 2, #231).

### Fixed
- A board with no PIC32 bootloader now says so, instead of timing out. The
  check for "the port came back as the application" only began sampling after
  the `post_force_boot_delay` settle, so an absence that started and ended
  inside that delay was never seen: the update waited the full
  `waiting_for_bootloader_timeout` and raised a generic timeout. Measured on
  hardware, the port was absent from about 0.6 s to 1.6 s after the write
  against a 1.5 s settle, leaving roughly 0.08 s visible to a 0.28 s poll
  cadence. The target port is now sampled every 50 ms from the `FORceBoot`
  write through the settle, so the absence is recorded when it happens; the
  refusal still comes from the wait loop, so `failed_state` stays
  `WAITING_FOR_BOOTLOADER`, and the settle keeps its cancellation check,
  including at a zero delay (#280).
- `FirmwareUpdateException` messages now carry the cause's own text. `str(exc)`
  was built from the failed state and operation alone, so a "this device does
  not appear to carry the PIC32 bootloader" refusal and an ordinary bootloader
  timeout rendered identically, and the timeout's VID/PID and poll count were
  lost; only `__cause__` had them. The first sentence is unchanged. The
  no-bootloader case also gets its own recovery guidance -- program a
  bootloader with a hardware programmer -- instead of advice to replug USB,
  which cannot add one; it is selected by exception type, not by matching the
  message text (#280).
- `update_wifi_module()` works with the default options. The default
  `wifi_flash_tool_arguments_template` never passed `/v <version>`, which
  `winc_flash_tool.cmd` needs to find its programmer image, so every update
  failed in `PROGRAMMING` with "Firmware release not found", after the device
  was already in WiFi-update mode. The template is now
  `/p {port} /d WINC1500 /v {version} /k /e /i aio /w`, and `{version}` is a
  new placeholder. `update_wifi_module()` takes a `firmware_version=`
  argument: pass the version `download_wifi_firmware()` returns with the
  path, which is now the bundle's version folder (`19.7.7` under
  `files/winc1500/`) rather than the release tag; a downloaded bundle
  without exactly one version raises `RuntimeError`.
  With the default tool and arguments (by value: the tool that runs is a
  file named `winc_flash_tool.cmd` and the template is exactly the one
  above), the update checks before anything is sent to the device, and
  raises `ValueError` unless the version is made of letters, digits and
  `. _ -`, `files/winc1500/<version>/firmware/programmer_firmware.bin`
  exists beside the tool (without `firmware_version=`, that folder must hold
  exactly one such version), and the port is made of letters, digits and
  `. _ : / -`; the flash request checked there is the one that runs. A
  custom tool or template that uses `{version}` gets the version given, or
  else the one version found across the bundle's `files/winc*/` folders
  (`ValueError` otherwise), filled in with the same cmd.exe checks as
  `{port}` and `{firmwarePath}`. Its arguments are not checked further, and
  making the tool use the version is the caller's job. A flash tool that
  cannot be found is still reported where it was before, when the flash
  request is built. A template without `{version}` behaves as before (#270).
- `update_firmware()` called from a message-received callback is refused at
  its entry, before anything reaches the device. It used to stop streaming
  first and only then refuse, so the caller got an exception AND a device
  whose stream had been stopped (#254, #255).
- `update_wifi_module()` likewise refuses a callback-thread call at its
  entry. There the earlier refusal was also swallowed: the version check
  catches the consumer-thread refusal of `get_lan_chip_info()` and answers
  "not up to date", so the update stopped streaming (two
  `SYSTem:STReam:STOP`s) before failing (#256).
- The protobuf schema decodes fields 70-72 as the firmware's streaming
  timebase (`stream_timer_freq`, `timestamp_ticks_per_sample`,
  `actual_rate_millihz`). They were declared as client-side `cap_*` fields,
  so a real SYSInfoPB frame reported its timer frequency as `cap_version`;
  the `cap_*` fields move to 80-85 (#157).
- With echo on, the device's protobuf reply no longer stalls behind the
  echoed command line. `ProtobufMessageParser` read the echo's first byte
  as a length prefix and waited for bytes that never came, so a
  `SYSTem:SYSInfoPB?` reply was never dispatched at all. The parser is now
  told what the library actually sent and skips an exact echo of it — plus
  a `DAQIFI> ` prompt, and a `**ERROR: ` line which goes to a sink rather
  than being dropped — but only at a frame boundary and only as a complete
  line, so a partial frame whose payload contains printable runs or CRLF is
  still held (#204 item 1, #231).
- A WiFi module update canceled while the flash tool was running no longer
  reports `FAILED` when the flash had already succeeded. The tool's success
  line is the authority on whether the module was programmed; what follows it
  leaves the USB-transparent bridge and restores the LAN configuration, so
  honouring a cancel there both misreported a completed update and left the
  device bridged with its LAN down. A cancel observed after that line is logged
  and the update completes; a cancel before it still recovers and reports
  `FAILED` (#190).
- A canceled firmware update chains `FirmwareUpdateCancelledError` as the
  `FirmwareUpdateException`'s `__cause__`. Telling "the user canceled" apart
  from "the update failed" previously meant naming a private sentinel (#190).
- A text exchange no longer leaves the protobuf consumer dead when a
  message-received callback delegates work to another thread and waits for
  it. The delegated `send()` blocked on the exchange lock, which stalled the
  callback, which made the exchange's consumer-stop time out; the capture
  went ahead anyway and the restart's failure was swallowed, so the consumer
  exited for good and a later `start_streaming()` reported success with
  nothing reading. The grace period lets the restart succeed, and a restart
  that still fails is recorded on the device (`delivery_fault`) instead of
  discarded (#238, #251).
- A text exchange started from a message-received callback is refused
  outright instead of killing the protobuf consumer. It ran on the
  consumer's own thread, so pausing the consumer stopped the thread it ran
  on, the restart raised and was swallowed, and the call returned a
  plausible result while nothing read the stream again — a later
  `start_streaming()` then reported streaming with no reader. The guard
  refused only when another exchange held the lock, so a callback that
  found it free — the common case — went through. `drain_errors`,
  `get_sd_card_files`, `request_sd_card_file_list`, `delete_sd_card_file`
  and `format_sd_card` now raise a `RuntimeError` naming the thread, and
  the consumer keeps reading (#238).
- An SD operation or text exchange started from a download's progress
  callback read the download's own remaining bytes and its end-of-file
  marker off the stream: the nested call reported success with the outer
  file's data while the download itself timed out short. A capture —
  whether it reads text or raw bytes — now marks itself for its whole
  duration, so a second one underneath it is refused (#225).
- An SD download the device ended with `__TRANSFER_ERROR__` (a card read
  error part-way through the file) waited out its whole timeout (30 s, or
  30 min for `SdCardFileReceiver`) and could leave the marker in the file.
  `SdCardFileReceiver` and `download_sd_card_file` now raise
  `SdCardTransferErrorException` (`file_name`, `bytes_received`), keeping
  the real content received before it. With a known size, marker text in
  the file is still content; a real mid-file error there surfaces at the
  idle timeout (#154).
- Live streaming timestamps jumped back to near zero every time the
  device's 32-bit tick counter rolled over (about every 86 s at 50 MHz,
  102 s at 42 MHz), in all three stream formats, so any session longer than
  that had wrong times. `StreamManager` now unwraps ticks per session: each
  is placed by its signed distance from the previous one, so time keeps
  rising across a rollover, a slightly older sample steps back a little,
  and the first sample of a session keeps its raw time. Limit: a gap in the
  device's own samples longer than half a period (42.9 s at 50 MHz) reads as
  a step back; a running stream doesn't produce one (#193).
- An unplugged serial (USB) device was never reported lost: pyserial's
  port stays open after an unplug, so the device stayed `Connected` while
  its reader logged a read error ten times a second forever. The reader
  now tells the serial transport how each read went, and five failed reads
  in a row with no success between are taken as the device gone: the
  transport reports itself disconnected, the device moves to
  `ConnectionStatus.Lost` and its reader stops, as for TCP. A single
  failed read that recovers changes nothing, and `disconnect()` is never
  reported as a loss (#191).
- SD listings on current firmware returned a file named `__END_OF_LIST__`:
  the firmware ends every listing with `__END_OF_LIST__ OK`, `INCOMPLETE`
  or `FAILED`, and a listing marked INCOMPLETE or FAILED came back as if
  it were the whole card. A listing that timed out came back as an empty
  card. The marker is no longer a file. The listing now empties the error
  queue, then sends `SYSTem:ERRor?` after `LIST?` to mark the end of the
  reply, and raises `SdCardListIncompleteException` when that answer never
  comes, when it is an error (the firmware's answer to an aborted listing),
  when the marker says INCOMPLETE or FAILED, or when the marker is missing
  on firmware 3.8.0 and later (which always sends one). On older firmware
  an empty listing is an empty directory only with a clean terminator. An
  error queue that can't be emptied first raises rather than being blamed
  on the listing. It isn't retried automatically. A missing directory
  (`[Error:4]` / `[Error:5] Failed to open directory`) raises
  `SdCardDirectoryNotFoundException`, a `SdCardFilesystemException`
  subclass. Echoes of the listing's own commands are dropped. The legacy
  `NyquistDevice.sd_list_files()` skips the marker and refuses a listing
  marked incomplete too (#188).
- The WiFi module update didn't follow the firmware's sequence.
  `LAN:FWUpdate` only requests the update; the following `LAN:APPLY` enters
  the USB-transparent bridge, and `LAN:APPLY` from the bridge leaves it. The
  update never sent that APPLY, and after a successful flash it restored LAN
  with the bridge still on, so the commands went raw to the WiFi chip and
  the console stayed dead until a power cycle. The update now sends
  `POWer:STATe 1`, `FWUpdate`, `APPLY`, waits until the bridge is up
  (on a board in WiFi retry backoff that takes up to 30 s; the update is
  refused up front on a board left in standby, or connected over TCP
  rather than USB serial, and stops any stream first), runs the tool,
  then sends `SYSTem:USB:SetTransparentMode 0` before the LAN restore. After a failed
  or cancelled update it sends the bridge exit and `APPLY` until the error
  queue shows the APPLY was accepted, then watches the console for longer
  than the firmware's longest WiFi restart delay, exiting again if the
  bridge comes up late. It saves nothing, and the failure says when the
  device could not be confirmed back to normal. Success now needs the flash
  tool's own success line, not just exit code 0, and the update waits for
  the OS to release the serial port before starting the tool. New options:
  `power_on_wifi_module_before_lan_update_mode`,
  `power_on_wifi_module_settle_delay`,
  `post_lan_disconnect_port_release_delay`,
  `post_usb_transparent_mode_exit_delay`, `wifi_recovery_timeout` (at least
  one 40 s bridge watch), `wifi_flash_success_marker` (#190).
- Every NQ3 DAC write was rejected by the firmware. The voltage setter sent
  `SOUR:VOLT:LEV <ch> <volts>`, which the firmware answers with -101
  Invalid character; it now sends `<ch>,<volts>`. The DAC enable commands
  (`ENAble:SOURce:DC`) no longer exist in the firmware, so
  `AnalogOutputChannel.enabled` and `AnalogOutputs.enable_all()` /
  `disable_all()` now raise `FeatureNotSupportedError` instead of a
  `CommandError` from the device; an output drives the voltage last set
  (#189).
- SD CSV logs written at voltage precision 0 (integer millivolts) were read
  as raw ADC codes, and `SdCardParseOptions.integer_units` applied to JSON
  only. CSV now follows the same option through the shared firmware value
  rule: `"millivolts"` reads integers as mV, unscaled; unset reads them as
  raw codes with one warning per parse; each sample's `analog_units` says
  which (#163).
- SD JSON logs written by the firmware parsed to no samples: the parser
  expected one object per line with an `analog` key, but the firmware
  writes a `{"meta":...}` header and then each sample object across several
  lines with `"ai":[{"ch":n,"val":v},...]` and `"di":[...]`. The file is now
  read as a sequence of JSON objects; the header supplies the tick rate
  and device name, analog values are calibrated by their `ch` number, and
  the old one-line `analog` form still parses (#163).
- `StreamManager.start()` read and discarded everything the board sent with
  its START reply: the CSV/JSON metadata header (so the tick rate and the
  column-to-channel mapping were lost for the session) and the first
  protobuf frames. Those bytes now seed the stream's own buffers; only a
  leading echo and prompt are dropped, and a START rejection is still
  detected (#162).
- Protobuf samples mapped values onto the caller's channel list instead of
  the channels enabled on the device, so an extra enabled channel's data
  was relabelled and the apparent rate doubled. Values now follow the
  device's enabled channels (read at start), and the caller's list selects
  which ones a sample keeps (#162).
- `analog_in_data_ts` is treated as an offset to `msg_time_stamp`, as
  `DaqifiOutMessage.proto` defines it, not as an absolute time (#162).
- SD CSV logs in the firmware's default voltage mode (volts with decimals)
  were truncated to whole volts: every value was converted to an integer as
  if it were a raw ADC code. A value written with decimals is now kept as
  volts, unscaled; integer values are still scaled as codes. A non-finite
  value skips its row instead of aborting the log (#163).
- SD downloads ended at the first `__END_OF_FILE__` token, so a file
  containing that text was cut short and reported as a success. With the
  size from the SD listing, exactly that many bytes are read and the marker
  must follow; a short or long transfer raises. Without a size the marker
  counts only at the end of the transfer, and the result's `size_verified`
  is False (#163).
- `get_sd_card_files()` ended an active SD logging session (it stops the
  stream and hands the bus back to LAN); it now refuses while logging, as
  delete and download do (#163).
- `request_sd_card_file_list()` and `get_sd_logging_state()` sent
  `SD:ENAble 1` during an SD recording, which the firmware handles by
  tearing the write session down. The listing now refuses while logging.
  `get_sd_logging_state()` asked `SD:LOGging?`, which no firmware
  implements, after that same `SD:ENAble 1`. The firmware has no query
  for the logging state, so it now returns this session's state, the same
  as `is_logging_to_sd_card`, without sending anything. A recording started
  by another client, another session or an earlier process reads `False`
  (#187).
- After a JSON or CSV SD logging session the device's stream format, one
  global setting shared with the live stream, stayed non-protobuf, so live
  streaming decoded nothing; `stop_sd_card_logging()` restores protobuf
  (#163).
- SD downloads lost leading CR/LF bytes of the file: they were stripped
  whether or not a prompt followed. Only CR/LF before a prompt are dropped
  now (#163).
- SD downloads ignored the destination's `write()` return value, so a raw
  stream that took only part of a chunk lost the rest; writes are now
  completed (#163).
- The text-command SD listing kept a `DAQIFI> ` prompt sharing a line with
  the first file name, so that file came out as `DAQIFI>` (#163).
- SD logs: consecutive frames with the same timestamp were merged even when
  each carried its own analog data, keeping only the first frame's values;
  only complementary frames (the firmware's separate analog and digital
  messages for one period) are merged now (#163).
- SD CSV logs: calibration was looked up by column position, but the
  firmware writes only enabled channels (`ain7_ts,ain7_val`), so a sparse
  log was scaled with the wrong channel's coefficients; it now follows the
  channel number in the column name (#163).
- `StreamManager.stop()` returned without sending STOP once a callback
  exception had moved the state to ERROR, leaving the board streaming; it
  forgot a worker still running after its 2 s join, so a restart ran two
  readers on one port; and called from inside the callback it tried to
  join its own thread and never sent STOP. stop() now sends STOP whenever
  the device was started, doesn't join from the worker itself, and
  start() refuses while a previous worker is still running (#162).
- SD-card operations on one device could interleave across threads: a raw
  capture (list, delete, download) didn't take the text-exchange lock, so a
  listing could switch the SPI bus under a download and read its reply off
  the same stream, which left the download hung and its file truncated.
  Every SD operation that switches the bus (list, delete, download, format,
  start/stop logging, the logging-state query) now runs inside that lock,
  including the restore of the LAN interface, as upstream does since
  daqifi-core #406/#417 (#164).
- The HID error messages told users to `pip install hid`, which is a
  different library with an incompatible API (`hid.Device`); the code
  needs the PyPI `hidapi` package (`hid.device()`). With the wrong package
  installed, bootloader enumeration silently found nothing and opening a
  device raised `AttributeError`. Both now raise an `ImportError` naming
  `hidapi`, and a `daqifi[hid]` extra installs it.
- Package homepage URL pointed at a repository that does not exist.
- PIC32 firmware update could erase a different board: a bootloader that was
  already enumerated before `SYSTem:FORceBoot` is no longer accepted; on Linux
  the bootloader must also sit on the board's own USB port; and the selected
  bootloader is opened by device path rather than by VID/PID (#161). See
  README "Several boards on one host" for the residual risk on other
  platforms.
- PIC32 firmware update erased flash for an image with no data records
  (EOF-only, or all data in the protected range); such images are now
  refused before any device I/O (#161).
- Intel HEX records whose byte count disagrees with their length, and data
  records that run into the protected range, are refused instead of
  accepted (#161).
- HEX data records whose escaped program frame exceeds one 64-byte HID
  report are split into 16-byte records instead of failing after erase (#161).
- Bootloader replies are now checked for framing, CRC, EOT and the command
  they answer; truncated or mismatched replies are no longer accepted (#161).
- WiFi module flashing passed the device's display name (`DaqifiDevice` by
  default) to the flash tool as its serial port; it now uses the serial
  transport's port, and fails before entering WiFi-update mode when there
  is none and no `wifi_port_override` (#161).
- WiFi flashing with a relative firmware or tool path looked the tool up
  relative to its own directory; paths are anchored to the caller's
  working directory first (#161).
- WiFi flashing through `winc_flash_tool.cmd` never ran on Windows: the
  `cmd.exe` arguments went through `list2cmdline`, whose `\"` escapes
  cmd.exe does not honour, so the script was "not recognized". Native
  Windows now passes one verbatim `/d /s /c "..."` line; under WSL the
  arguments go separately (WSL quotes them) and Linux paths are translated
  with `wslpath -w` (#161).
- The `cmd.exe` line now runs with `/v:off`, so `!NAME!` in a path is not
  expanded where delayed expansion is on in the registry; under WSL the
  arguments template's own literals are checked for cmd.exe
  metacharacters like the substituted values, and on native Windows a `%`
  in the template is refused (#161).
- The WiFi flash arguments template is split into arguments before the
  port and firmware path are put in, each as one whole argument, so a
  value is never parsed again: an apostrophe inside a quoted
  `"{firmwarePath}"` no longer fails after the device entered update
  mode, a placeholder the template already quoted is quoted once on the
  cmd.exe line (nested quotes left `&` in the path bare), and a native
  tool's arguments go as a list (C-runtime quoting, so a path ending in a
  backslash no longer swallows the next argument). An unbalanced template
  is refused before update mode (#161).
- The arguments template is split by the rules of the program that will
  read it: cmd.exe rules for a `.cmd`/`.bat` script, C-runtime rules for a
  Windows program (natively, or an `.exe`/`.com` started from WSL, whose
  firmware path is translated with `wslpath -w`), and shlex for a POSIX
  program. A native tool's `-c "print(\"done\")"` and a WSL `.exe`'s
  `C:\fw\image.bin` were mangled before (#161).
- A `.cmd` template's `^` escapes are consumed as cmd.exe does (`A^&B` is
  `A&B`; inside quotes `^` stays literal); they were kept and then quoted,
  so the script got `^&` (#161).
- A Ctrl-C while `SubprocessRunner` was joining its output readers skipped
  the rest of cleanup, so a descendant still holding stdout kept firing
  the caller's callbacks after `run()` had raised. The cleanup now always
  runs, and the interrupt is re-raised afterwards (#161).
- README: a bootloader that has sat idle stops answering (Windows selective
  suspend); the updater then stops before ERASE (#161).
- README: the idle bootloader is suspended about 5–6 s after it enumerates
  (11 bench trials), not about 37 s as first stated; see
  daqifi-nyquist-firmware #1172 (#174).
- `SubprocessRunner` killed only the direct child on timeout, so a
  descendant holding the pipes kept `run()` blocked; the whole process
  tree is killed now (a process group on POSIX, a Job Object on Windows,
  which also reaches workers whose launcher has already exited), and a
  surviving descendant can no longer hang cleanup. A run is complete only
  when its output pipes close, so a descendant's late failure output is
  captured (#161).
- On Windows, a string argument list reached the child with literal quote
  characters; it is now passed through as the command line verbatim (#161).
- `FirmwareVersion` aliases (`3.0.0b1`, `3.0.0beta1`, `3.0.0-beta.1`)
  compared as both greater than each other, so the update check offered
  the installed firmware as an update (#161).
- Over TCP, every `execute_text_command` left the protobuf consumer
  stopped (its reader was blocked in a socket read and could not be
  restarted), so no stream frame was dispatched again until reconnect.
  TCP reads are now bounded to 0.5 s, as upstream does (#164).
- A device closing its TCP connection (reboot, Wi-Fi drop) went
  unnoticed: the session stayed "connected" and the reader spun on empty
  reads. End of stream now marks the transport disconnected, raises a
  status event, and the device reports `ConnectionStatus.Lost` (#164).
- `connect()` and `disconnect()` on one device no longer run alongside each
  other (port of upstream `LifecycleGate`): a `connect()` that finds one in
  progress waits `lifecycle_lock_timeout` (10 s) and then raises
  `TimeoutError` without opening anything; a `disconnect()` waits
  `teardown_lock_timeout` (30 s) and then only marks the device
  Disconnected. A transport loss is reported as `Lost` without tearing the
  consumer down from the transport's thread (#164).
- `StreamManager` fell behind a board streaming at its configured rate:
  the callback thread slept a whole sample period after every sample, and
  `read()` slept 1 ms after every sample, so the backlog of undelivered
  samples grew for the whole session (about 70 a second at 1 kHz) until
  buffers overflowed. Readers now wait only when a poll finds nothing
  (#192).
- README examples that failed as written now run: streaming reads
  `sample.channels` and imports `time`; the SD example uses
  `get_sd_card_files()` and `file_name`/`size`; the CSV export's source
  accepts `cancel_event`; the firmware readiness probe uses
  `drain_errors()`; the Quick Start, `examples/basic_adc.py` and the
  package docstring set the DAC and input range only on NQ3.
  `examples/streaming_callback.py` measures its duration in device time.
  The README no longer points at a missing `testing/suites/`, names
  classes that don't exist, lists `pyyaml` as a runtime dependency or
  sends support requests to the firmware repo. `tests/test_readme_examples.py`
  runs the examples against fakes (#197).
- Docstrings that had gone stale: text replies on `DaqifiStreamingDevice`,
  per-channel DIO commands, the SD CSV/JSON parsers, the TCP socket view's
  end of stream and HID `disconnect()` waiting for a read (#197).
- SD CSV rows with an empty `,,` pair (a channel with no conversion that
  period, or every analog pair of a DIO-only row) were dropped whole; the
  missing channel is now left out of that row. A stray `ch` line before the
  column header no longer hides it. Protobuf logs' raw ADC codes are marked
  `analog_units="raw"` and warn when nothing supplies the scaling, float
  values are marked `"volts"`, and calibration follows the channels given
  in `analog_channels` rather than the packed position. The calibration
  offset is added after the internal scale factor, as the firmware does
  (#194).
- A PIC32 HEX image with data outside the lower program-flash panel (the
  upper panel, boot flash), which the bootloader neither erases nor programs
  since firmware #909, is refused before any device I/O instead of being
  flashed partly or over unerased flash (#198).
- `DaqifiStreamingDevice` reported every DIO pin as an input and every
  analog channel as disabled: it now reads the status message's direction
  mask (field 37, bit set = input) and enable mask (field 22). A pin or
  channel the device doesn't report keeps the old default (#202).
- Two legacy `DigitalIOChannel` direction or state setters run at once on
  one device could lose one update (an unlocked read-modify-write of the
  port mask); they now share a per-device lock (#202).
- `NyquistDevice.create_stream` raised `NameError` instead of
  `ConfigurationError` for an invalid channel (and for every call on a
  board with no analog inputs, which now says so); `sd_get_file_size`
  raised `AttributeError` before `sd_list_files` had run and now returns
  0 (#203).
- After a WiFi module update, restoring LAN sent `LAN:APPLY` then
  `LAN:SAVE`; when the firmware's apply gate refused the apply (a REINIT
  in flight), the separate SAVE still persisted the unapplied settings. It
  now sends `LAN:APPLY 1`, which saves only an accepted apply (#220).
- CSV export progress fired only when the running count landed exactly on
  a multiple of 5000 (with 7 channels, twice in 70,000 samples); it now
  fires as each multiple is passed. Formula neutralisation skips any
  Unicode whitespace before `=`, `+`, `-` or `@`, and fields with
  whitespace at their edges are quoted (#195).
- Live JSON streaming: a digital-only record no longer becomes a fake 0 V
  sample; one malformed record no longer discards the good ones buffered
  behind it; records are logged at debug level instead of printed to stdout
  (#199).
- Items carried forward from #163 (#206): `start_streaming` accepts up to
  the firmware's 22000 Hz ceiling instead of 1000 (the device refuses a
  rate its channel configuration can't sustain); `TimestampProcessor` no
  longer accumulates whole-microsecond rounding step by step; an unusable
  CSV `# Timestamp Tick Rate:` header reads as absent instead of aborting
  the parse; the CSV row parser lets `MemoryError` through.
- Live JSON and CSV streaming read the firmware's values as millivolts. At
  the firmware's default voltage precision they are volts with decimals, so
  JSON reported 2.5 V as 0.0025 V and CSV dropped the channel. Both now use
  the SD-log parsers' rule: decimals are volts, integers follow
  `integer_units` (unset: raw codes, with a warning). A stream at voltage
  precision 0 now needs `integer_units="millivolts"` (#222).
- Serial discovery (`DeviceFinder`, `SerialDeviceFinder`) probes only DAQiFi
  application ports (USB 04D8:F794, plus CDC-ACM ports whose IDs can't be
  read) instead of every port, so it no longer writes SCPI (including a
  power-on) to unrelated devices; on macOS a board is listed once. Each
  probe has a hard timeout: one hung port no longer blocks discovery, and
  isn't probed again while its abandoned probe runs (#196).
- `WiFiDeviceFinder` fills `DeviceInfo.local_interface_address` with the NIC
  a device answered on (#196).
- `update_network_configuration` ends with `LAN:APPLY 1`, which applies the
  configuration and, only if the apply is accepted, saves it, in one
  firmware handler. The save it sent after the apply never arrived over a
  WiFi/TCP control link (the apply restarts the WiFi module), and the old
  configuration came back at the next reboot (#196).
- `execute_text_command` caps every exchange at five times
  `response_timeout_ms` when `max_total_ms` isn't given, reads LF-only
  replies, and treats a blank-only reply as an answer instead of waiting
  out the timeout (#201).
- `send()` cut off by a `disconnect()` on another thread raised a raw
  `ValueError` and overwrote Disconnected with Lost/Error; it now raises
  `DeviceNotConnectedError(is_shutting_down=True)` and the status stays
  Disconnected (#201).
- An SD operation (list, delete, format, download) that stopped a live
  stream left the device state saying Streaming. It now leaves the device
  Ready and logs that it stopped the stream; it doesn't resume it, so call
  `start_streaming()` again when you're ready (#200).
- A transport error after `DELete` was sent now raises
  `SdCardDeleteOutcomeUnknownException` with the cause chained, since the
  file may be gone or not; one before it was sent stays a definite failure
  (#200).
- A delete the device refused returned success with the file still there,
  because the first reply's code was thrown away. It now raises
  `SdCardOperationException`. A -200 from a card fault partway through a
  delete also reads as refused, though the file is gone; list the card to
  check (#200, #242).
- `enable_adc_channels` (and `start_sd_card_logging(channel_mask=...)`) take
  a decimal mask only: a hex mask like `"FF"` was sent, the firmware refused
  it, and the recording ran with the previous channel set (#200).
- `run_sd_benchmark` takes its size in KB, 1 to 1024, as the firmware does
  (#200).

### Known issues
- **An SD download can lose the head of a file whose content begins with
  the device's own console framing.** If a file's first bytes are a
  `DAQIFI> ` prompt, the echoed `SYSTem:STORage:SD:GET` line for that same
  file, a line ending and another `DAQIFI> ` -- byte for byte what an idle
  console sends ahead of a real download -- `sd_get_file` and
  `sd_get_file_binary` remove them as framing. The loss is the length of
  that framing, so it grows with the filename: 49 bytes for `log.csv`, 214
  for a 176-character name. A file that merely begins with `DAQIFI> ` loses
  those 8 bytes. Before 0.2.0 the text download already lost these bytes
  and the binary download kept most or all of them. Ordinary log files are
  not affected. The shortened file is returned without an error. A
  device-side fix is in progress (daqifi/daqifi-nyquist-firmware#1265);
  python-core will use it under #260.
- **After an SD download times out, the next download on the same device
  object can return the previous file's bytes.** A timeout leaves the rest
  of that file still arriving, and the next `sd_get_file` or
  `sd_get_file_binary` reads it as part of its own file, with no error.
  There is no verified workaround yet, so do not trust a download made on
  the same device object after one has timed out. Tracked in #268.
- **On a device whose bootloader predates
  daqifi/daqifi-nyquist-firmware#1141, a firmware update erases the
  settings saved on the device.** Those bootloaders erase all of program
  flash before writing, and the device keeps its settings there: the WiFi
  configuration (it returns to the factory access point), the device's other
  saved settings, and its factory and user calibration. This affects every
  bootloader that reports version 1.x, and 2.0 bootloaders built before that
  fix; the version number cannot tell the two 2.0 builds apart.
  `update_firmware` logs the bootloader's version at INFO level. The update
  itself succeeds and the new firmware verifies. Before updating, record the
  WiFi settings, so they can be entered again afterwards, and back up the ADC
  calibration with the procedure in
  [docs/calibration_backup_restore.md](docs/calibration_backup_restore.md),
  which restores both calibration banks exactly. Programming a current
  bootloader removes the problem; that needs a hardware programmer, and
  python-core cannot do it.

## [0.1.0]

Initial development version: a port of the C# daqifi-core library covering
transport (USB CDC, TCP, USB HID), device and channel control, protobuf
streaming, Wi-Fi discovery, SD card operations, CSV export and the firmware
update service. Never tagged; 0.2.0 is the first tagged release.
