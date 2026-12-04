from flowbatch.timers import ActivityTimer


def feed(timer, status, done, total, start, end, step=1.0, run_key=None):
    """Observe every `step` seconds from start to end, like the queue polling does."""
    t = start
    snap = None
    while t <= end + 1e-9:
        snap = timer.observe(status, done, total, run_key=run_key, now=t)
        t += step
    return snap


def test_only_running_time_is_counted_and_queued_or_stopped_time_is_frozen():
    timer = ActivityTimer()
    timer.observe("queued", 0, 3, now=0)                       # waiting for the browser: not counted
    feed(timer, "running", 0, 3, start=10, end=69)             # 60 s of work, polled every second
    snap = timer.observe("running", 1, 3, now=70)
    assert snap["elapsed_ms"] == 60_000
    assert snap["average_ms"] == 60_000
    assert snap["eta_ms"] == 120_000
    frozen = timer.observe("stopped", 1, 3, now=500)
    assert frozen["elapsed_ms"] == 60_000 and frozen["active"] is False
    assert frozen["eta_ms"] is None
    resumed = timer.observe("running", 1, 3, now=600)          # resume keeps accumulated time
    assert resumed["elapsed_ms"] == 60_000
    feed(timer, "running", 1, 3, start=601, end=640)
    done = timer.observe("done", 3, 3, now=700)
    assert done["elapsed_ms"] == 100_000 and done["eta_ms"] == 0


def test_a_new_run_after_done_starts_from_zero():
    timer = ActivityTimer()
    feed(timer, "running", 0, 2, start=0, end=49)
    timer.observe("done", 2, 2, now=50)
    queued = timer.observe("queued", 0, 2, now=1000)
    assert queued["elapsed_ms"] == 0 and queued["done"] == 0
    assert timer.observe("running", 0, 2, now=1010)["elapsed_ms"] == 0
    assert feed(timer, "running", 0, 2, start=1011, end=1020)["elapsed_ms"] == 10_000


def test_run_key_change_resets_even_without_fresh_status():
    timer = ActivityTimer()
    feed(timer, "running", 40, 100, start=0, end=30, run_key="render-a")
    snap = timer.observe("running", 40, 100, run_key="render-a", now=30)
    assert snap["elapsed_ms"] == 30_000 and snap["eta_ms"] == 45_000
    fresh = timer.observe("running", 0, 100, run_key="render-b", now=100)
    assert fresh["elapsed_ms"] == 0 and fresh["done"] == 0


def test_silence_longer_than_the_gap_limit_is_not_counted():
    timer = ActivityTimer()
    timer.observe("running", 0, 5, now=0)
    timer.observe("running", 0, 5, now=1)
    snap = timer.observe("running", 0, 5, now=3600)   # nobody polled for an hour
    assert snap["elapsed_ms"] == 1_000 + 5_000        # only up to the 5 s gap limit is credited
