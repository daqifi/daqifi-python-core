"""#162 items 2-4: StreamManager.stop() must always stop the device and must
never leave two acquisition threads, or deadlock when called from a callback.

The board is an in-memory pyserial stand-in driven by the real
SerialInterface; it answers the SCPI the manager sends and, once started,
emits one JSON sample per poll."""

import itertools
import threading
import time

import pytest

from daqifi._internal.comm import SerialInterface
from daqifi.streaming import StreamManager, StreamState


class _FakeSerial:
    out_waiting = 0  # #263: the send path drains this queue, bounded
    def __init__(self, enabled_mask=1):
        self.is_open = True
        self.rx = bytearray()
        self.lock = threading.Lock()
        self.writes = []
        self.enabled_mask = enabled_mask
        self.streaming = False
        self._ts = itertools.count(1)

    def write(self, data):
        command = data.decode().strip()
        self.writes.append(command)
        with self.lock:
            if command == "ENABle:VOLTage:DC?":
                self.rx += f"{self.enabled_mask}\r\n".encode()
            elif command.startswith("SYSTem:ERRor?"):
                self.rx += b'0,"No error"\r\n'
            elif "STREAM:START" in command.upper():
                self.streaming = True
            elif "STOP" in command.upper():
                self.streaming = False
        return len(data)

    def flush(self):
        pass

    @property
    def in_waiting(self):
        with self.lock:
            if self.streaming:
                self.rx += ('{"ts":%d,"ai":[{"ch":0,"val":1000}]}\n' % next(self._ts)).encode()
            return len(self.rx)

    def read(self, n):
        with self.lock:
            out = bytes(self.rx[:n])
            del self.rx[:n]
            return out

    def close(self):
        self.is_open = False


def _manager():
    fake = _FakeSerial()
    comm = SerialInterface("TEST-NOT-A-PORT", timeout=0.3)
    comm._serial = fake
    return StreamManager(comm, channels=[0], sample_rate=100, format=1), fake


def _stops(fake):
    return sum("STOP" in w.upper() for w in fake.writes)


def _wait(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


def test_stop_after_a_callback_error_still_stops_the_device() -> None:
    # Item 2: the error moved the state to ERROR and stop() returned early.
    stream, fake = _manager()

    def boom(sample):
        raise ValueError("boom")

    stream.start(callback=boom)
    _wait(lambda: stream.state == StreamState.ERROR)
    stream.stop()
    assert _stops(fake) == 1 and not fake.streaming
    assert stream.state == StreamState.STOPPED


def test_a_worker_outliving_stop_blocks_a_second_one() -> None:
    # Item 3: stop() dropped a thread still alive after its 2 s join, so a
    # restart ran two readers on one port.
    stream, fake = _manager()
    release = threading.Event()
    in_callback = threading.Event()

    def slow(sample):
        in_callback.set()
        release.wait(10)

    stream.start(callback=slow)
    assert in_callback.wait(5)
    stream.stop()  # returns after its 2 s join; the worker is still in the callback
    assert not fake.streaming
    with pytest.raises(RuntimeError, match="previous streaming thread"):
        stream.start(callback=slow)
    old_worker = stream._thread
    release.set()
    _wait(lambda: not old_worker.is_alive())
    stream.start(callback=lambda sample: None)  # allowed once the old worker is gone
    assert stream._thread is not old_worker
    stream.stop()


def test_stop_from_inside_the_callback_stops_the_device() -> None:
    # Item 4: stop() joined its own thread ("cannot join current thread"),
    # the state went to ERROR and STOP was never sent.
    stream, fake = _manager()
    stream.start(callback=lambda sample: stream.stop())
    _wait(lambda: _stops(fake) >= 1)
    _wait(lambda: not stream._thread or not stream._thread.is_alive())
    assert not fake.streaming
    assert stream.state == StreamState.STOPPED
    assert _stops(fake) == 1


def test_stop_sends_stop_when_the_worker_could_not_be_started(monkeypatch) -> None:
    # Audit finding on #178 (round 2): Thread.start() failing (thread quota)
    # after START reached the board left an unstarted thread behind, and
    # stop()'s join raised "cannot join thread before it is started"
    # before STOP was sent, on every attempt.
    stream, fake = _manager()

    def refuse(self):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(threading.Thread, "start", refuse)
    with pytest.raises(Exception):
        stream.start(callback=lambda sample: None)
    monkeypatch.undo()
    assert fake.streaming  # START reached the board
    stream.stop()
    assert _stops(fake) == 1 and not fake.streaming


def test_a_restart_from_the_first_callback_cannot_add_a_second_worker() -> None:
    # Audit finding on #178 (round 3): the worker reference was published
    # after worker.start(), so a first callback calling stop() then start()
    # could see no worker and launch a second one. The reference is now
    # published first; the restart is refused while the worker (the
    # caller itself) is alive.
    stream, fake = _manager()
    outcome = []

    def first(sample):
        if outcome:
            return
        stream.stop()
        try:
            stream.start(callback=lambda s: None)
            outcome.append("restarted")
        except RuntimeError as exc:
            outcome.append(str(exc))

    stream.start(callback=first)
    _wait(lambda: outcome)
    assert "previous streaming thread" in outcome[0]
    _wait(lambda: not stream._thread or not stream._thread.is_alive())
    assert _stops(fake) == 1 and not fake.streaming


def test_the_worker_reference_is_published_before_the_worker_runs(monkeypatch) -> None:
    # pc#328: callback mode starts two threads, the port reader and the
    # worker. Each is identified by its role; neither may start unpublished.
    stream, fake = _manager()
    seen = []
    real_start = threading.Thread.start

    def checking_start(thread):
        reader = stream._reader
        seen.append("worker" if thread is stream._thread else
                    "reader" if reader is not None and thread is reader._thread
                    else "unpublished")
        return real_start(thread)

    monkeypatch.setattr(threading.Thread, "start", checking_start)
    stream.start(callback=lambda sample: None)
    monkeypatch.undo()
    stream.stop()
    assert sorted(seen) == ["reader", "worker"], seen


def test_an_interrupt_inside_thread_start_keeps_a_live_worker(monkeypatch) -> None:
    # Audit finding on #178 (round 4): KeyboardInterrupt delivered inside
    # Thread.start() after the worker had launched cleared the reference,
    # so stop() couldn't join it and a restart added a second worker.
    stream, fake = _manager()
    release = threading.Event()
    entered = threading.Event()
    real_start = threading.Thread.start

    def interrupted_start(thread):
        real_start(thread)  # the worker is running...
        if thread is not stream._thread:
            return None  # (pc#328: the port reader starts first)
        raise KeyboardInterrupt  # ...when the interrupt lands

    def blocking(sample):
        entered.set()
        release.wait(10)

    monkeypatch.setattr(threading.Thread, "start", interrupted_start)
    with pytest.raises(KeyboardInterrupt):
        stream.start(callback=blocking)
    monkeypatch.undo()
    worker = stream._thread
    assert worker is not None
    assert entered.wait(5)  # the worker is inside its callback
    stream.stop()  # the audit's sequence: stop, then restart, worker still busy
    assert not fake.streaming
    with pytest.raises(RuntimeError, match="previous streaming thread"):
        stream.start(callback=lambda sample: None)
    release.set()
    _wait(lambda: not worker.is_alive())


def test_an_interrupt_before_the_worker_is_visibly_alive_keeps_it(monkeypatch) -> None:
    # Audit finding on #178 (round 5): the interrupt can land after the
    # native thread launched but before CPython marks it started (ident
    # None, not yet alive); judging "never started" there forgot a worker
    # that then ran. Simulated by launching the thread just after raising.
    stream, fake = _manager()
    release = threading.Event()
    entered = threading.Event()
    real_start = threading.Thread.start

    def late_start(thread):
        if thread is not stream._thread:
            return real_start(thread)  # (pc#328: the port reader)
        timer = threading.Timer(0.1, lambda: real_start(thread))
        real_start(timer)  # (start() itself is patched)
        raise KeyboardInterrupt

    def blocking(sample):
        entered.set()
        release.wait(10)

    monkeypatch.setattr(threading.Thread, "start", late_start)
    with pytest.raises(KeyboardInterrupt):
        stream.start(callback=blocking)
    monkeypatch.setattr(threading.Thread, "start", real_start)
    assert stream._thread is not None  # kept although it wasn't alive yet
    assert entered.wait(5)
    stream.stop()
    with pytest.raises(RuntimeError, match="previous streaming thread"):
        stream.start(callback=lambda sample: None)
    release.set()
    _wait(lambda: not stream._thread or not stream._thread.is_alive())


def test_a_worker_whose_bootstrap_resumes_after_a_restart_never_reads(monkeypatch) -> None:
    # Audit findings on #178 (round 6): an interrupt inside Thread.start()
    # before bootstrap, then stop() and start(): the stale worker came up
    # later beside the new one. Each session now has its own stop event, so
    # the stale worker finds its event set and never reads.
    stream, fake = _manager()
    gate = threading.Event()
    real_start = threading.Thread.start
    stale_calls = []

    def gated_start(thread):
        if thread is not stream._thread:
            return real_start(thread)  # (pc#328: the port reader)
        timer = threading.Timer(0, lambda: (gate.wait(10), real_start(thread)))
        real_start(timer)
        raise KeyboardInterrupt

    monkeypatch.setattr(threading.Thread, "start", gated_start)
    with pytest.raises(KeyboardInterrupt):
        stream.start(callback=stale_calls.append)
    monkeypatch.setattr(threading.Thread, "start", real_start)
    stream.stop()  # the stale worker hasn't come up yet
    deliverers = set()

    def fresh(sample):
        deliverers.add(threading.get_ident())

    stream.start(callback=fresh)
    gate.set()  # now the stale worker's bootstrap resumes
    time.sleep(0.5)  # both would be delivering by now
    stream.stop()
    # Workers call the manager's current callback, so a stale reader would
    # show up as a second thread delivering to the new session.
    assert stale_calls == []
    assert len(deliverers) == 1


def test_stop_sends_stop_when_join_refuses_a_bootstrapping_thread(monkeypatch) -> None:
    # Round 6, medium: ident is set before CPython marks the thread started;
    # join() then raises "cannot join thread before it is started" and STOP
    # was never sent.
    stream, fake = _manager()
    stream.start(callback=lambda sample: None)

    def refusing_join(self, timeout=None):
        raise RuntimeError("cannot join thread before it is started")

    monkeypatch.setattr(threading.Thread, "join", refusing_join)
    stream.stop()
    monkeypatch.undo()
    assert _stops(fake) == 1 and not fake.streaming


@pytest.mark.parametrize("late", [False, True], ids=["launched", "late-bootstrap"])
def test_an_interrupt_inside_the_readers_start_leaves_no_reader(monkeypatch, late) -> None:
    # pc#328 r4: the port reader starts before the worker. An interrupt
    # inside its start() (after the native launch, or before its bootstrap
    # resumes) must leave no thread reading the port and no session that
    # looks alive: the worker never starts, the state is ERROR, stop()
    # still sends STOP, and a new session starts normally.
    stream, fake = _manager()
    real_start = threading.Thread.start
    reader_reads = []
    real_read = fake.read

    def counting_read(n=1):
        if threading.current_thread().name == "daqifi-port-reader":
            reader_reads.append(n)
        return real_read(n)

    gate = threading.Event()

    def interrupted_start(thread):
        if thread is stream._thread:
            return real_start(thread)
        if late:
            timer = threading.Timer(0, lambda: (gate.wait(10), real_start(thread)))
            real_start(timer)
        else:
            real_start(thread)
        raise KeyboardInterrupt

    monkeypatch.setattr(fake, "read", counting_read)
    monkeypatch.setattr(threading.Thread, "start", interrupted_start)
    with pytest.raises(KeyboardInterrupt):
        stream.start(callback=lambda sample: None)
    monkeypatch.setattr(threading.Thread, "start", real_start)
    # A reader that launched may have read inside the interrupt window,
    # before start() stopped it; from the caller's side on, nothing reads.
    reads_at_interrupt = len(reader_reads)
    reader = stream._reader
    gate.set()                      # a late bootstrap resumes now
    time.sleep(0.2)
    assert not reader.is_alive()
    assert len(reader_reads) == reads_at_interrupt
    if late:
        assert reader_reads == []   # it came up with its flag already set
    assert not stream._thread.is_alive()
    assert stream._state == StreamState.ERROR
    stream.stop()
    assert _stops(fake) == 1 and not fake.streaming
    got = []
    stream.start(callback=got.append)
    threads = (stream._reader, stream._thread)
    _wait(lambda: got)
    stream.stop()
    assert not any(t.is_alive() for t in threads)

