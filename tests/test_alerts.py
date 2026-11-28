from dbsync.alerts import PhoneAlerter


def make(enabled=True):
    sent, now = [], [1000.0]
    a = PhoneAlerter("/x/notify.sh", enabled, runner=sent.append, clock=lambda: now[0])
    return a, sent, now


def test_one_push_per_state_change():
    a, sent, now = make()
    assert a.observe("conflict", "1 conflicted file(s)", "/Python/my-notes")
    assert not a.observe("conflict", "1 conflicted file(s)")      # same state: no repeat
    assert sent[0][2:] == ["dbsync: conflict", "4", "warning"] and "/Python/my-notes" in sent[0][1]
    a.observe("synced", "")
    assert a.observe("conflict", "again")                         # new state change
    assert len(sent) == 2


def test_errors_rate_limited_to_15_minutes():
    a, sent, now = make()
    assert a.observe("error", "boom")
    a.observe("synced", ""); now[0] += 60
    assert not a.observe("error", "boom")                         # flapping within 15 min
    now[0] += 15 * 60
    a.observe("synced", "")
    assert a.observe("error", "boom")
    assert len(sent) == 2


def test_disabled_sends_nothing():
    a, sent, _ = make(enabled=False)
    assert not a.observe("error", "x") and not sent
