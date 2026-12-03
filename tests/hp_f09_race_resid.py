"""hivepress-09 · 争用失败测：余量扣减令牌互斥。

复现「余量扣减令牌互斥，败方出库正式区保持空」。不依赖线程调度碰运气，
而用确定性交错刻画争用窗口的两个失败面：

1. 抢锁落败（409）：胜方已持 drum:{id} 令牌未放，败方走完整出库流程，
   必须在互斥层被挡，outbound_cuts 正式区零写入、桶余不动。
2. 持锁重读判超余（400）：两笔各 20kg、桶余仅 30，串行落到同一事务口径时，
   第二笔持锁后重读桶余（已变 10），必须判超余拒写，禁止按陈旧快照扣成 -10。

甲写法不变量：无论哪种败法，败方正式区保持空、桶余绝不负数、全库只一条胜方单据。
"""
from __future__ import annotations

import pytest
from fastapi import HTTPException

from backend import cold_flow, mutex, store

from tests.hp_f09_overcut import _sealed_ticket


def _conn(client):
    import app as app_mod
    return app_mod.db()


def test_loser_blocked_by_mutex_writes_zero_formal_rows(client, auth):
    ticket_id, _ = _sealed_ticket(client, auth,
                                  session_code="EX-F09R", fill_code="F-F09R",
                                  ticket_code="G-F09R", kg_filled=30.0)
    conn = _conn(client)
    lock_name = "drum:1"

    cuts_before = cold_flow.list_cuts(conn)
    # 胜方先把扣减令牌拿走不释放，模拟争用窗口
    mutex.acquire(conn, lock_name, "winner")
    try:
        with pytest.raises(HTTPException) as exc:
            cold_flow.outbound_cut(
                conn,
                cut_code="OUT-F09R-LOSER",
                drum_id=1,
                ticket_id=ticket_id,
                kg_out=20,
                actor="loser",
            )
        assert exc.value.status_code == 409
        # 败方出库正式区保持空
        cuts_during = cold_flow.list_cuts(conn)
        assert len(cuts_during) == len(cuts_before)
        assert all(c["cut_code"] != "OUT-F09R-LOSER" for c in cuts_during)
        drum = store.fetchone(conn, "SELECT residual_kg FROM drum_units WHERE id=1")
        assert abs(float(drum["residual_kg"]) - 30.0) < 1e-9
    finally:
        mutex.release(conn, lock_name, "winner")

    # 胜方随后正常扣减，正式区只落这一条，桶余 30 -> 10
    win = cold_flow.outbound_cut(
        conn,
        cut_code="OUT-F09R-WIN",
        drum_id=1,
        ticket_id=ticket_id,
        kg_out=20,
        actor="winner",
    )
    assert win["cut_code"] == "OUT-F09R-WIN"
    cuts_after = cold_flow.list_cuts(conn)
    race_rows = [
        c for c in cuts_after
        if c["cut_code"] in ("OUT-F09R-LOSER", "OUT-F09R-WIN")
    ]
    assert len(race_rows) == 1
    drum = store.fetchone(conn, "SELECT residual_kg, status FROM drum_units WHERE id=1")
    assert abs(float(drum["residual_kg"]) - 10.0) < 1e-9


def test_second_cut_rechecks_live_residual_and_rejects_overdraft(client, auth):
    """串行争用落同一口径：桶余 30，两笔各 20，第二笔持锁重读须判超余。"""
    ticket_id, _ = _sealed_ticket(client, auth,
                                  session_code="EX-F09R2", fill_code="F-F09R2",
                                  ticket_code="G-F09R2", kg_filled=30.0)
    conn = _conn(client)

    first = cold_flow.outbound_cut(
        conn, cut_code="OUT-F09R2-1", drum_id=1, ticket_id=ticket_id,
        kg_out=20, actor="keeper",
    )
    assert first["kg_out"] == 20

    from backend.policy import PolicyError
    with pytest.raises(PolicyError) as exc:
        cold_flow.outbound_cut(
            conn, cut_code="OUT-F09R2-2", drum_id=1, ticket_id=ticket_id,
            kg_out=20, actor="keeper",
        )
    assert "余量" in str(exc.value)

    cuts = cold_flow.list_cuts(conn)
    rows = [c for c in cuts if c["cut_code"] in ("OUT-F09R2-1", "OUT-F09R2-2")]
    assert len(rows) == 1  # 败方正式区保持空
    drum = store.fetchone(conn, "SELECT residual_kg, status FROM drum_units WHERE id=1")
    assert abs(float(drum["residual_kg"]) - 10.0) < 1e-9
    assert float(drum["residual_kg"]) >= 0  # 绝不禁扣成 -10


def test_concurrent_overcut_pair_leaves_zero_dirty_rows(client, auth):
    """双笔皆超余（各 40 > 桶余 30）：无论谁先谁后，全败、正式区零增、桶余不动。"""
    ticket_id, _ = _sealed_ticket(client, auth,
                                  session_code="EX-F09R3", fill_code="F-F09R3",
                                  ticket_code="G-F09R3", kg_filled=30.0)
    conn = _conn(client)
    from backend.policy import PolicyError

    for code in ("OUT-F09R3-1", "OUT-F09R3-2"):
        with pytest.raises(PolicyError):
            cold_flow.outbound_cut(
                conn, cut_code=code, drum_id=1, ticket_id=ticket_id,
                kg_out=40, actor="keeper",
            )
    cuts = cold_flow.list_cuts(conn)
    assert all(c["cut_code"] not in ("OUT-F09R3-1", "OUT-F09R3-2") for c in cuts)
    drum = store.fetchone(conn, "SELECT residual_kg FROM drum_units WHERE id=1")
    assert abs(float(drum["residual_kg"]) - 30.0) < 1e-9

    # 互斥痕迹可审计（前面的成功扣减留有 won 痕迹）
    mx = mutex.list_state(conn)
    assert any(t["lock_name"] == "drum:1" for t in mx["traces"])


def test_same_actor_second_request_cannot_double_spend_residual(client, auth):
    """同 actor 并发的真实事故面：同一账号两笔各 20、桶余 30。

    即便同 actor 重入互斥，条件 UPDATE 余量守卫也必须让第二笔拒写，
    正式区只一条、桶余停在 10，禁止「两条正式扣余只扣一次」的双花。
    """
    ticket_id, _ = _sealed_ticket(client, auth,
                                  session_code="EX-F09R4", fill_code="F-F09R4",
                                  ticket_code="G-F09R4", kg_filled=30.0)
    conn = _conn(client)
    from backend.policy import PolicyError

    first = cold_flow.outbound_cut(
        conn, cut_code="OUT-F09R4-1", drum_id=1, ticket_id=ticket_id,
        kg_out=20, actor="keeper",
    )
    assert first["kg_out"] == 20
    # 同 actor 紧接着第二笔（重入窗口），守卫必须拦下
    with pytest.raises((PolicyError, HTTPException)):
        cold_flow.outbound_cut(
            conn, cut_code="OUT-F09R4-2", drum_id=1, ticket_id=ticket_id,
            kg_out=20, actor="keeper",
        )

    cuts = cold_flow.list_cuts(conn)
    rows = [c for c in cuts if c["cut_code"] in ("OUT-F09R4-1", "OUT-F09R4-2")]
    assert len(rows) == 1  # 败方正式区保持空，禁止双花
    drum = store.fetchone(conn, "SELECT residual_kg FROM drum_units WHERE id=1")
    assert abs(float(drum["residual_kg"]) - 10.0) < 1e-9


def test_same_actor_reentry_blocked_while_lock_held(client, auth):
    """互斥令牌真正排他：同 actor 对未到期锁重入抢锁须 409。"""
    ticket_id, _ = _sealed_ticket(client, auth,
                                  session_code="EX-F09R5", fill_code="F-F09R5",
                                  ticket_code="G-F09R5", kg_filled=30.0)
    conn = _conn(client)
    lock_name = "drum:1"
    mutex.acquire(conn, lock_name, "keeper")
    try:
        with pytest.raises(HTTPException) as exc:
            mutex.acquire(conn, lock_name, "keeper")
        assert exc.value.status_code == 409
    finally:
        mutex.release(conn, lock_name, "keeper")
