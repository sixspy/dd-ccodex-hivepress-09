"""hivepress-09 · 失败测乙：冷库出库页把超扣映成成功假绿。

「余量与扣余假绿分册」——后端拒绝口径与前端假绿提示分两册钉：
- 后端侧：超余请求 HTTP 层必须是 400 错误响应，不得回 2xx 成功体；
- 前端侧（frontend/cold.html 出库扣余卡）：
  * 提交前必须按当前所选蜜桶的桶余做同屏超余拦截，超余不得发出成功态；
  * 失败路径必须走错误 toast（HP.toast(..., true)），成功提示只能在请求成功后出现；
  * 蜜桶下拉必须同屏带出桶余（余{residual_kg}），让桶余与扣余米同屏可核。
"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
COLD_HTML = (ROOT / "frontend" / "cold.html").read_text(encoding="utf-8")

from tests.hp_f09_overcut import _sealed_ticket  # noqa: E402


def test_overcut_api_is_error_not_green(client, auth):
    ticket_id, _ = _sealed_ticket(client, auth,
                                  session_code="EX-F09B", fill_code="F-F09B",
                                  ticket_code="G-F09B")
    r = client.post(
        "/api/outbound",
        headers=auth,
        json={"cut_code": "OUT-F09B-MIRAGE", "drum_id": 1,
              "ticket_id": ticket_id, "kg_out": 999},
    )
    # 假绿事故：超余却回 200。修复后必须是 4xx 错误。
    assert r.status_code >= 400
    body = r.json()
    assert "detail" in body and "余量" in body["detail"]
    # 正式区零增，页面刷新后也不会出现这条「成功」扣余
    cuts = client.get("/api/outbound", headers=auth).json()
    assert all(c["cut_code"] != "OUT-F09B-MIRAGE" for c in cuts)


def test_cold_page_shows_residual_alongside_cut_form():
    """桶余与扣余米同屏：出库蜜桶下拉必须带桶余数字。"""
    assert "drum_id2" in COLD_HTML
    assert "residual_kg" in COLD_HTML
    # 下拉标签须把桶余与桶号同屏展示
    assert "余${d.residual_kg}" in COLD_HTML


def test_cold_page_blocks_overcut_before_green_toast():
    """出库页不得把超扣映成成功假绿：先拦截/失败走红 toast。"""
    # 必须存在客户端超余拦截逻辑（读取所选桶 residual_kg 并比较 kg_out）
    assert "residual_kg" in COLD_HTML
    assert "kg_out" in COLD_HTML
    # 成功提示只能位于成功 await 之后，且 catch 分支必须用错误 toast
    assert "HP.toast(e.message, true)" in COLD_HTML
    # 超余拦截提示必须是错误 toast（第二参数 true），不得只弹普通成功 toast
    assert "HP.toast(" in COLD_HTML
    green_line = [ln for ln in COLD_HTML.splitlines() if "扣余完成" in ln]
    assert green_line and "true" not in green_line[0]
    # 超余拦截的红 toast 存在（含余量字样且标记错误）
    over_toast = [
        ln for ln in COLD_HTML.splitlines()
        if "HP.toast(" in ln and "true" in ln and "余量" in ln
    ]
    assert over_toast, "超余点击必须走错误 toast，禁止假绿"
