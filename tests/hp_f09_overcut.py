"""hivepress-09 · 失败测甲：扣减超过桶余，仍落入正式出库扣余区。

夹具「扣减超过桶余仍正式出库」：
锁群 → 开摇 → 结场 → 封桶（桶余 35kg）→ 采样 → 正式定级证，
随后下发 40kg 超余扣减。正确口径（甲写法）必须整笔拒写：
- API 返回 400（PolicyError），不得返回 2xx；
- outbound_cuts 正式扣余区零增；
- drum_units.residual_kg 与 status 保持原样，零脏增；
- event_journal 不得出现 outbound.cut 成功事件。
"""
from __future__ import annotations

import pytest

from backend import cold_flow, store
from backend.policy import PolicyError


def _sealed_ticket(client, auth, *, session_code="EX-F09A", fill_code="F-F09A",
                   ticket_code="G-F09A", drum_id=1, kg_filled=35.0):
    client.patch("/api/stubs/humid", headers=auth, json={"linked": True, "last_rh": 52})
    client.patch("/api/stubs/optics", headers=auth, json={"linked": True, "last_brix": 81.5})
    supers = client.get("/api/supers?colony_id=2", headers=auth).json()
    r = client.post(
        "/api/sessions",
        headers=auth,
        json={"session_code": session_code, "colony_id": 2,
              "super_ids": [supers[0]["id"]], "note": ""},
    )
    assert r.status_code == 200, r.text
    session_id = r.json()["id"]
    draft = client.post(
        "/api/fills",
        headers=auth,
        json={"fill_code": fill_code, "session_id": session_id,
              "drum_id": drum_id, "kg_filled": kg_filled, "as_shadow": False},
    )
    assert draft.status_code == 200, draft.text
    fill_id = draft.json()["id"]
    assert client.post(f"/api/sessions/{session_id}/close", headers=auth).status_code == 200
    sealed = client.post(f"/api/fills/{fill_id}/seal", headers=auth)
    assert sealed.status_code == 200, sealed.text
    sample = client.post(
        "/api/samples",
        headers=auth,
        json={"fill_id": fill_id, "moisture_pct": 17.5, "brix": 81.0},
    )
    assert sample.status_code == 200, sample.text
    ticket = client.post(
        "/api/grades",
        headers=auth,
        json={"ticket_code": ticket_code, "fill_id": fill_id, "as_shadow": False},
    )
    assert ticket.status_code == 200, ticket.text
    return ticket.json()["id"], fill_id


def test_overcut_rejected_and_zero_formal_rows(client, auth):
    ticket_id, _ = _sealed_ticket(client, auth)

    cuts_before = client.get("/api/outbound", headers=auth).json()
    drum_before = next(
        d for d in client.get("/api/drums", headers=auth).json() if d["id"] == 1
    )
    assert abs(float(drum_before["residual_kg"]) - 35.0) < 1e-9

    # 夹具「扣减超过桶余仍正式出库」：40 > 桶余 35
    over = client.post(
        "/api/outbound",
        headers=auth,
        json={"cut_code": "OUT-F09A-OVER", "drum_id": 1,
              "ticket_id": ticket_id, "kg_out": 40},
    )
    assert over.status_code == 400, over.text
    assert "余量" in over.json()["detail"]

    # 正式扣余区零增
    cuts_after = client.get("/api/outbound", headers=auth).json()
    assert len(cuts_after) == len(cuts_before)
    assert all(c["cut_code"] != "OUT-F09A-OVER" for c in cuts_after)

    # 桶余与状态保持原样，零脏增
    drum_after = next(
        d for d in client.get("/api/drums", headers=auth).json() if d["id"] == 1
    )
    assert abs(float(drum_after["residual_kg"]) - float(drum_before["residual_kg"])) < 1e-9
    assert drum_after["status"] == drum_before["status"]

    # 审计流不得记成功扣余
    journal = client.get("/api/journal?limit=200", headers=auth).json()
    assert not any(j["verb"] == "outbound.cut" and "OUT" in (j["subject"] or "") for j in journal)
    assert not any(j["verb"] == "outbound.cut" for j in journal)


def test_overcut_does_not_drive_residual_negative(client, auth):
    ticket_id, _ = _sealed_ticket(client, auth,
                                  session_code="EX-F09A2", fill_code="F-F09A2",
                                  ticket_code="G-F09A2", kg_filled=10.0)
    # 桶余 10，连扣 8 后再扣 5：第二次超余必须拒写，桶余停在 2
    first = client.post(
        "/api/outbound",
        headers=auth,
        json={"cut_code": "OUT-F09A-OK", "drum_id": 1,
              "ticket_id": ticket_id, "kg_out": 8},
    )
    assert first.status_code == 200, first.text
    second = client.post(
        "/api/outbound",
        headers=auth,
        json={"cut_code": "OUT-F09A-BAD", "drum_id": 1,
              "ticket_id": ticket_id, "kg_out": 5},
    )
    assert second.status_code == 400, second.text
    drum = next(d for d in client.get("/api/drums", headers=auth).json() if d["id"] == 1)
    assert abs(float(drum["residual_kg"]) - 2.0) < 1e-9
    assert float(drum["residual_kg"]) >= 0
    cuts = client.get("/api/outbound", headers=auth).json()
    assert len([c for c in cuts if c["cut_code"] in ("OUT-F09A-OK", "OUT-F09A-BAD")]) == 1


def test_stale_snapshot_overcut_still_formally_inserted(client, auth, monkeypatch):
    """夹具「扣减超过桶余仍正式出库」直连复现。

    争用窗口里，请求持有的桶余快照可能是旧值：另一会话已把桶余从 35 扣到 10，
    本请求仍拿着 residual=35 的陈旧快照下发 30kg 扣减（30 > 实时余量 10）。
    现状代码锁内不重读、按旧快照落表 → 正式扣余区被插入且桶余被写成负数。
    修复（甲写法）后：锁内重读桶余、同事务校验，超余整笔拒写、零脏增。
    """
    ticket_id, _ = _sealed_ticket(client, auth,
                                  session_code="EX-F09A3", fill_code="F-F09A3",
                                  ticket_code="G-F09A3", kg_filled=35.0)
    # 先合法扣掉 25，实时桶余变为 10
    ok = client.post(
        "/api/outbound",
        headers=auth,
        json={"cut_code": "OUT-F09A3-SEED", "drum_id": 1,
              "ticket_id": ticket_id, "kg_out": 25},
    )
    assert ok.status_code == 200, ok.text

    import app as app_mod
    conn = app_mod.db()
    drum = store.fetchone(conn, "SELECT * FROM drum_units WHERE id=1")
    assert abs(float(drum["residual_kg"]) - 10.0) < 1e-9
    stale = dict(drum)
    stale["residual_kg"] = 35.0  # 争用窗口中的陈旧快照

    real_fetchone = store.fetchone
    calls = {"n": 0}

    def stale_fetchone(c, sql, args=()):
        # 仅第一次读桶（锁外快照）返回旧值；持锁后的重读必须命中真实库，
        # 否则就不是「陈旧快照」事故，而是把库永久改成 35。
        if (
            isinstance(sql, str)
            and "FROM drum_units WHERE id=?" in sql
            and args and args[0] == 1
        ):
            calls["n"] += 1
            if calls["n"] == 1:
                return dict(stale)
        return real_fetchone(c, sql, args)

    monkeypatch.setattr(cold_flow.store, "fetchone", stale_fetchone)

    cuts_before = cold_flow.list_cuts(conn)
    with pytest.raises(PolicyError) as exc:
        cold_flow.outbound_cut(
            conn,
            cut_code="OUT-F09A3-STALE",
            drum_id=1,
            ticket_id=ticket_id,
            kg_out=30,
            actor="keeper",
        )
    assert "余量" in str(exc.value)
    assert calls["n"] >= 2  # 锁外快照 + 锁内重读，两道读都得发生

    # 正式扣余区零增、桶余零脏增（不得被写成 -20）
    cuts_after = cold_flow.list_cuts(conn)
    assert len(cuts_after) == len(cuts_before)
    assert all(c["cut_code"] != "OUT-F09A3-STALE" for c in cuts_after)
    drum_now = store.fetchone(conn, "SELECT * FROM drum_units WHERE id=1")
    assert abs(float(drum_now["residual_kg"]) - 10.0) < 1e-9
    assert float(drum_now["residual_kg"]) >= 0
