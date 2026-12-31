from sysperf.freezer_model import (
    ACTIVE,
    CACHED,
    FROZEN,
    CachedProcessFSM,
    FreezeConfig,
)


def test_freeze_after_debounce():
    fsm = CachedProcessFSM("com.example", FreezeConfig(debounce_ms=10_000))
    fsm.on_background(1_000)
    assert fsm.state == CACHED
    assert fsm.is_killable_by_lmkd()

    fsm.tick(5_000)  # 还没到防抖时间
    assert fsm.state == CACHED
    assert not fsm.is_frozen()

    fsm.tick(11_000)  # 1000 + 10000 = 11000
    assert fsm.state == FROZEN
    assert fsm.is_frozen()
    assert fsm.is_killable_by_lmkd()


def test_foreground_unfreezes():
    fsm = CachedProcessFSM("com.example", FreezeConfig(debounce_ms=1_000))
    fsm.on_background(0)
    fsm.tick(5_000)
    assert fsm.state == FROZEN
    fsm.on_foreground(6_000)
    assert fsm.state == ACTIVE
    assert not fsm.is_frozen()
    assert not fsm.is_killable_by_lmkd()


def test_freeze_disabled():
    fsm = CachedProcessFSM("com.example", FreezeConfig(debounce_ms=1_000, freeze_enabled=False))
    fsm.on_background(0)
    fsm.tick(100_000)
    assert fsm.state == CACHED
    assert not fsm.is_frozen()
