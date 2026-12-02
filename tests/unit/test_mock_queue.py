"""The simulated vendor queue.

This is the experiment instrument, so the wait has to be a controlled function
of depth rather than something approximate. No real vendor lets you set queue
depth, which is why the measurements come from here.
"""

import pytest


@pytest.fixture
def mock(monkeypatch):
    monkeypatch.setenv("FLUX_QUANTUM_MOCK", "1")
    import importlib
    from flux_quantum.backends import mock as mockmod

    importlib.reload(mockmod)
    return mockmod.MockBackend()


def test_defaults_match_what_ibm_measured(mock, monkeypatch):
    """ibm_marrakesh at depth 0 took 10 to 12 seconds to dequeue, so the fixed
    overhead is not invented."""
    for v in ("QUEUE", "SERVICE_TIME", "BASE_OVERHEAD", "JITTER"):
        monkeypatch.delenv("FLUX_QUANTUM_MOCK_" + v, raising=False)
    opts = mock.scout_options({})
    assert opts["base_overhead"] == 10.0
    assert opts["queue_depth"] == 0
    assert opts["service_time"] == 0.1
    assert opts["jitter"] == 0.0


def test_wait_is_linear_in_depth(mock):
    base = {"base_overhead": 10.0, "service_time": 0.5, "jitter": 0.0}
    assert mock.queue_wait(dict(base, queue_depth=0)) == 10.0
    assert mock.queue_wait(dict(base, queue_depth=10)) == 15.0
    assert mock.queue_wait(dict(base, queue_depth=100)) == 60.0


def test_deterministic_without_jitter(mock):
    opts = {"queue_depth": 7, "service_time": 1.0, "base_overhead": 2.0}
    assert len({mock.queue_wait(opts) for _ in range(5)}) == 1


def test_jitter_is_repeatable_with_a_seed(mock):
    a = {
        "queue_depth": 10,
        "service_time": 1.0,
        "base_overhead": 0.0,
        "jitter": 0.5,
        "seed": 7,
    }
    b = dict(a, seed=8)
    assert mock.queue_wait(a) == mock.queue_wait(a)
    assert mock.queue_wait(a) != mock.queue_wait(b)


def test_priority_wait_sleeps_the_computed_time(mock):
    """The scout blocks here while the classical sits held, which is the whole
    point, so the total slept has to be the queue wait."""
    slept = []
    clock = [0.0]

    def fake_sleep(s):
        slept.append(s)
        clock[0] += s

    ok, why = mock.wait_for_priority(
        {"queue_depth": 5, "service_time": 2.0, "base_overhead": 0.0},
        sleep=fake_sleep,
        now=lambda: clock[0],
    )
    assert ok
    assert sum(slept) == pytest.approx(10.0)
    assert "depth 5" in why


def test_depth_zero_still_waits_the_overhead(mock):
    slept = []
    clock = [0.0]

    def fake_sleep(s):
        slept.append(s)
        clock[0] += s

    ok, why = mock.wait_for_priority(
        {"queue_depth": 0, "base_overhead": 10.0},
        sleep=fake_sleep,
        now=lambda: clock[0],
    )
    assert ok and sum(slept) == pytest.approx(10.0)


def test_position_is_reported_while_draining(mock, capsys):
    """The scout output carries the same position series a real vendor gives,
    so the experiment reads one format either way."""
    mock.wait_for_priority(
        {"queue_depth": 3, "service_time": 0.0, "base_overhead": 0.0},
        sleep=lambda s: None,
        now=lambda: 0.0,
    )
    out = capsys.readouterr().out
    assert "position 3" in out and "position 1" in out


def test_the_knobs_are_environment_variables(mock, monkeypatch):
    """Experiment parameters, not submit options. A run sets them once in
    the environment and every submit in it sees the same queue."""
    monkeypatch.setenv("FLUX_QUANTUM_MOCK_QUEUE", "25")
    monkeypatch.setenv("FLUX_QUANTUM_MOCK_SERVICE_TIME", "0.5")
    monkeypatch.setenv("FLUX_QUANTUM_MOCK_SESSION", "forced")
    opts = mock.scout_options({"hold": "probe"})
    assert opts["queue_depth"] == 25 and opts["service_time"] == 0.5
    assert opts["session"] == "forced"


def test_polling_quantizes_detection_to_the_next_tick(mock):
    """The real backends only learn the queue drained on a poll, so with a
    poll interval the mock returns on the grid, not the instant the wait
    elapses: a 7 s wait polled at 2 s is seen at 8 s."""
    slept = []
    clock = [0.0]

    def fake_sleep(s):
        slept.append(s)
        clock[0] += s

    ok, why = mock.wait_for_priority(
        {"queue_depth": 7, "service_time": 1.0, "base_overhead": 0.0, "poll": 2.0},
        sleep=fake_sleep,
        now=lambda: clock[0],
    )
    assert ok
    assert sum(slept) == pytest.approx(8.0)
    assert set(slept) == {2.0}
    assert "seen at the 8.0s poll" in why


def test_poll_zero_keeps_the_event_driven_return(mock):
    """Tests and callers that count exact seconds can turn polling off."""
    slept = []
    clock = [0.0]

    def fake_sleep(s):
        slept.append(s)
        clock[0] += s

    ok, _ = mock.wait_for_priority(
        {"queue_depth": 5, "service_time": 2.0, "base_overhead": 0.0, "poll": 0},
        sleep=fake_sleep,
        now=lambda: clock[0],
    )
    assert ok and sum(slept) == pytest.approx(10.0)


def test_poll_default_matches_the_real_backends(mock, monkeypatch):
    """The real backends poll every 5 s, so the mock does too unless the
    experiment sets FLUX_QUANTUM_MOCK_POLL."""
    monkeypatch.delenv("FLUX_QUANTUM_MOCK_POLL", raising=False)
    assert mock.scout_options({})["poll"] == 5.0
    monkeypatch.setenv("FLUX_QUANTUM_MOCK_POLL", "2")
    assert mock.scout_options({})["poll"] == 2.0


def test_positions_are_reported_on_the_poll_grid(mock, capsys):
    slept = []
    clock = [0.0]

    def fake_sleep(s):
        slept.append(s)
        clock[0] += s

    mock.wait_for_priority(
        {"queue_depth": 10, "service_time": 1.0, "base_overhead": 0.0, "poll": 2.0},
        sleep=fake_sleep,
        now=lambda: clock[0],
    )
    out = capsys.readouterr().out
    lines = [l for l in out.splitlines() if "queued at position" in l]
    assert len(lines) == 5  # one per tick before the drain
    assert "position 10" in out


def test_deep_queues_throttle_the_position_reports(mock, capsys):
    """Thousands of flushed lines through the job shell are thousands of KVS
    appends for nothing; however deep the queue, about fifty reports do."""
    mock.wait_for_priority(
        {"queue_depth": 500, "service_time": 0.0, "base_overhead": 0.0},
        sleep=lambda s: None,
        now=lambda: 0.0,
    )
    out = capsys.readouterr().out
    lines = [l for l in out.splitlines() if "queued at position" in l]
    assert len(lines) <= 60
    assert "position 500" in out and "position 1" in out
