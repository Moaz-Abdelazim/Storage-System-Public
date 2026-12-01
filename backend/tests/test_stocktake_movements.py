"""
الجرد مع استمرار الحركة: وقت العد لكل سطر، المتوقع وقت العد، الحركات قبل/بعد العد، الاعتماد الجزئي، وسجل حركات المخزون (ledger).

القواعد (قرار صاحب المشروع):
- بنسجل وقت العد الفعلي لكل منتج (cutoff).
- حركات قبل وقت العد: بتحدّث الكمية الأصلية المتوقعة.   متوقع وقت العد = لقطة الجرد + الحركات لحد وقت العد.
- حركات بعد وقت العد: بنحتفظ بنتيجة العد وبنراعيها في الرصيد النهائي.   فرق الجرد = المعدود - المتوقع وقت العد.
- الرصيد النهائي المتوقع = الرصيد الحالي + فرق الجرد.
- الاعتماد الجزئي: السطور السليمة بتتعتمد والمشكوك فيها بتفضل معلّقة للمراجعة.
"""
import io
import threading
from collections import defaultdict
from datetime import timedelta

import pandas as pd
import pytest
from sqlalchemy import update

from app import models
from app.timezone_utils import now_cairo

from .helpers import get_product, location_qty, make_location, make_product, make_warehouse

XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


# ---------------------------------------------------------------- helpers
def _setup(c, qty=4, name="صنف", extra=None):
    """مخزن + موقع A1 + منتج برصيد qty + جلسة جرد مفتوحة. بيرجّع (wh, loc, product, stocktake, line)."""
    wh = make_warehouse(c)
    a = make_location(c, warehouse_id=wh["id"], code="A1")
    p = make_product(c, name, price=10, locations=[(a["id"], qty)])
    st = c.post("/api/stocktakes", json={"warehouse_id": wh["id"]}).json()
    return wh, a, p, st, _line(c, st["id"], p["id"], a["id"])


def _view(c, sid, **params):
    r = c.get(f"/api/stocktakes/{sid}", params={"page_size": 200, **params})
    assert r.status_code == 200, r.text
    return r.json()


def _line(c, sid, pid, loc_id=None):
    return next(l for l in _view(c, sid)["items"] if l["product_id"] == pid and (loc_id is None or l["location_id"] == loc_id))


def _sell(c, p, loc, q):
    r = c.post("/api/stock/out", json={"items": [{"product_id": p["id"], "quantity": q, "location_id": loc["id"]}]})
    assert r.status_code in (200, 201), r.text
    return r.json()


def _receive(c, p, loc, q):
    r = c.post("/api/stock/in", json={"items": [{"product_id": p["id"], "quantity": q, "location_id": loc["id"]}]})
    assert r.status_code in (200, 201), r.text


def _count(c, sid, line_id, qty, **kw):
    return c.put(f"/api/stocktakes/{sid}/counts", json={"counts": [{"line_id": line_id, "counted_qty": qty, **kw}]})


def _approve(c, sid):
    s = c.post(f"/api/stocktakes/{sid}/submit")
    assert s.status_code == 200, s.text
    return c.post(f"/api/stocktakes/{sid}/approve")


def _qty(c, p, loc):
    return location_qty(get_product(c, p["id"]), loc["id"])


# ---------------------------------------------------------------- السيناريوهات الأساسية (اللي طلبها صاحب المشروع)
def test_sale_before_count_updates_expected_and_leaves_balance_2(admin):
    """افتح 4، بيع 2، عدّ 2: المتوقع وقت العد 2، الفرق 0، والاعتماد يسيب الرصيد 2 (القديم كان بيوصّله 0)."""
    wh, a, p, st, line = _setup(admin)
    _sell(admin, p, a, 2)
    assert _count(admin, st["id"], line["line_id"], 2).status_code == 200
    l = _line(admin, st["id"], p["id"])
    assert (l["system_qty"], l["counted_qty"], l["expected_qty"], l["diff"]) == (4, 2, 2, 0)
    assert l["out_before_count"] == 2 and l["in_before_count"] == 0 and l["out_after_count"] == 0
    assert l["state"] == "ready" and l["counted_at"]
    r = _approve(admin, st["id"])
    assert r.status_code == 200, r.text
    assert _qty(admin, p, a) == 2
    assert r.json()["status"] == "approved"


def test_sale_after_count_before_approval_keeps_the_sale(admin):
    """افتح 4، بيع 2، عدّ 2، بيع 1 قبل الاعتماد: فرق التسوية 0 والنهائي 1 (البيع بعد العد محفوظ)."""
    wh, a, p, st, line = _setup(admin)
    _sell(admin, p, a, 2)
    _count(admin, st["id"], line["line_id"], 2)
    _sell(admin, p, a, 1)
    l = _line(admin, st["id"], p["id"])
    assert (l["expected_qty"], l["diff"], l["current_qty"], l["final_qty"]) == (2, 0, 1, 1)
    assert l["out_after_count"] == 1 and l["state"] == "ready"
    r = _approve(admin, st["id"])
    assert r.status_code == 200, r.text
    assert _qty(admin, p, a) == 1


def test_shortage_after_a_sale_is_measured_against_expected_at_count_time(admin):
    """افتح 4، بيع 2، عدّ 1: الفرق -1 (مش -3) والنهائي 1."""
    wh, a, p, st, line = _setup(admin)
    _sell(admin, p, a, 2)
    _count(admin, st["id"], line["line_id"], 1)
    l = _line(admin, st["id"], p["id"])
    assert (l["expected_qty"], l["diff"], l["final_qty"], l["line_status"]) == (2, -1, 1, "shortage")
    assert _approve(admin, st["id"]).status_code == 200
    assert _qty(admin, p, a) == 1


def test_receipt_before_count_updates_expected(admin):
    """افتح 4، استلام 5، عدّ 9: مفيش فرق (القديم كان هيحسبه زيادة 5 ويوصّل الرصيد 14)."""
    wh, a, p, st, line = _setup(admin)
    _receive(admin, p, a, 5)
    _count(admin, st["id"], line["line_id"], 9)
    l = _line(admin, st["id"], p["id"])
    assert (l["expected_qty"], l["diff"], l["in_before_count"]) == (9, 0, 5)
    assert "الوارد قبل العد: 5" in l["movement_note"]
    assert _approve(admin, st["id"]).status_code == 200
    assert _qty(admin, p, a) == 9


def test_movement_summary_text_before_and_after_count(admin):
    wh, a, p, st, line = _setup(admin)
    _receive(admin, p, a, 5)
    _count(admin, st["id"], line["line_id"], 9)
    _sell(admin, p, a, 3)
    l = _line(admin, st["id"], p["id"])
    assert (l["in_before_count"], l["out_before_count"], l["in_after_count"], l["out_after_count"]) == (5, 0, 0, 3)
    assert "الوارد قبل العد: 5" in l["movement_note"] and "الصادر بعد العد: 3" in l["movement_note"]
    assert l["moved_since_open"] is True
    assert (l["system_qty"], l["counted_qty"], l["final_qty"]) == (4, 9, 6)       # الأصلية، المعدودة، النهائي المتوقع


def test_summary_header_is_a_summary_not_per_movement_details(admin):
    wh, a, p, st, line = _setup(admin)
    _sell(admin, p, a, 1)
    _sell(admin, p, a, 1)
    _count(admin, st["id"], line["line_id"], 2)
    l = _line(admin, st["id"], p["id"])
    assert l["out_before_count"] == 2                                              # رقم مجمّع مش حركتين
    assert l["movement_note"].count("الصادر قبل العد") == 1


def test_transfer_into_a_new_location_is_not_counted_twice(admin):
    """تحويل 1 من A1 لـ B1 أثناء الجلسة، وصنف لقيته في B1: الأصلية لـ B1 هي الرصيد وقت إضافته (مفيش زيادة وهمية)."""
    wh, a, p, st, line = _setup(admin)
    b = make_location(admin, warehouse_id=wh["id"], code="B1", name="رف ب")
    assert admin.post("/api/locations/transfer", json={"product_id": p["id"], "from_location_id": a["id"], "to_location_id": b["id"], "quantity": 1}).status_code == 200
    _count(admin, st["id"], line["line_id"], 3)
    assert _line(admin, st["id"], p["id"], a["id"])["diff"] == 0
    assert admin.post(f"/api/stocktakes/{st['id']}/lines", json={"product_id": p["id"], "location_id": b["id"], "counted_qty": 1}).status_code == 201
    lb = _line(admin, st["id"], p["id"], b["id"])
    assert (lb["system_qty"], lb["expected_qty"], lb["diff"]) == (1, 1, 0)
    assert _approve(admin, st["id"]).status_code == 200
    prod = get_product(admin, p["id"])
    assert (location_qty(prod, a["id"]), location_qty(prod, b["id"]), prod["quantity"]) == (3, 1, 4)


def test_reservation_completed_and_void_after_count_are_movements(admin):
    wh, a, p, st, line = _setup(admin, qty=10)
    inv = admin.post("/api/stock/out", json={"items": [{"product_id": p["id"], "quantity": 3, "location_id": a["id"]}], "status": "quote"}).json()
    assert admin.post(f"/api/stock/out/{inv['id']}/reserve").status_code == 200
    _count(admin, st["id"], line["line_id"], 10)                                   # الحجز لوحده مش حركة رصيد
    assert _line(admin, st["id"], p["id"])["out_before_count"] == 0
    assert admin.post(f"/api/stock/out/{inv['id']}/complete").status_code == 200   # إتمام الحجز بعد العد = صادر بعد العد
    l = _line(admin, st["id"], p["id"])
    assert (l["out_after_count"], l["final_qty"], l["diff"]) == (3, 7, 0)
    assert admin.post(f"/api/stock/out/{inv['id']}/void", json={"reason": "سبب تجربة"}).status_code == 200       # إلغاء الصرف = وارد بعد العد
    l = _line(admin, st["id"], p["id"])
    assert (l["in_after_count"], l["out_after_count"], l["final_qty"]) == (3, 3, 10)
    assert _approve(admin, st["id"]).status_code == 200 and _qty(admin, p, a) == 10


# ---------------------------------------------------------------- نفس السيناريوهات بالرصيد النهائي بس (من غير أي حقل جديد): بتثبت السلوك الغلط على القديم
@pytest.mark.parametrize("sell_before, count, sell_after, expected_final", [
    (2, 2, 0, 2),     # افتح 4، بيع 2، عدّ 2: الرصيد النهائي 2 (القديم: 0)
    (2, 2, 1, 1),     # + بيع 1 بعد العد وقبل الاعتماد: النهائي 1 (القديم: الاعتماد بيترفض 409)
    (2, 1, 0, 1),     # عدّ 1 بعد بيع 2: فرق -1 والنهائي 1 (القديم: الاعتماد بيترفض 409)
])
def test_final_balance_only_scenarios(admin, sell_before, count, sell_after, expected_final):
    wh, a, p, st, line = _setup(admin)
    _sell(admin, p, a, sell_before)
    assert _count(admin, st["id"], line["line_id"], count).status_code == 200
    if sell_after:
        _sell(admin, p, a, sell_after)
    r = _approve(admin, st["id"])
    assert r.status_code == 200, r.text
    assert _qty(admin, p, a) == expected_final


# ---------------------------------------------------------------- تصحيح كتابة مقابل إعادة عد
def test_correction_keeps_the_count_time_but_recount_moves_it(admin):
    wh, a, p, st, line = _setup(admin)
    p2 = make_product(admin, "صنف2", price=5, locations=[(a["id"], 4)])
    st = admin.post("/api/stocktakes", json={"warehouse_id": wh["id"]}).json()
    l1, l2 = _line(admin, st["id"], p["id"], a["id"]), _line(admin, st["id"], p2["id"], a["id"])
    _count(admin, st["id"], l1["line_id"], 3)                    # غلطة كتابة (الفعلي 4)
    _count(admin, st["id"], l2["line_id"], 3)
    _sell(admin, p, a, 2)
    _sell(admin, p2, a, 2)
    again = _count(admin, st["id"], l1["line_id"], 4)            # من غير نوع التعديل: مرفوض
    assert again.status_code == 400 and "تصحيح" in again.json()["detail"]
    assert _count(admin, st["id"], l1["line_id"], 4, kind="correction").status_code == 200
    assert _count(admin, st["id"], l2["line_id"], 4, kind="recount").status_code == 200
    c1, c2 = _line(admin, st["id"], p["id"], a["id"]), _line(admin, st["id"], p2["id"], a["id"])
    assert (c1["expected_qty"], c1["diff"], c1["final_qty"]) == (4, 0, 2)      # التصحيح ما حرّكش وقت العد: البيع بعده
    assert (c2["expected_qty"], c2["diff"], c2["final_qty"]) == (2, 2, 4)      # إعادة العد وقتها بعد البيع: المتوقع 2 والمعدود 4
    assert c1["counted_at"] == _line(admin, st["id"], p["id"], a["id"])["counted_at"]


def test_correction_cannot_change_the_count_time(admin):
    wh, a, p, st, line = _setup(admin)
    _count(admin, st["id"], line["line_id"], 4)
    r = _count(admin, st["id"], line["line_id"], 3, kind="correction", declared_count_at=now_cairo().isoformat())
    assert r.status_code == 400


# ---------------------------------------------------------------- وقت العد المعلن (Excel أو إدخال متأخر)
def _xlsx(rows):
    buf = io.BytesIO()
    pd.DataFrame(rows).to_excel(buf, index=False)
    return buf.getvalue()


def test_excel_import_without_count_time_is_pending_review_not_guessed(admin):
    wh, a, p, st, line = _setup(admin)
    data = _xlsx([{"رقم السطر": line["line_id"], "الكمية المعدودة": 4}])
    r = admin.post(f"/api/stocktakes/{st['id']}/import", files={"file": ("s.xlsx", data, XLSX)})
    assert r.status_code == 200 and r.json()["applied"] == 1
    l = _line(admin, st["id"], p["id"])
    assert l["counted_qty"] == 4 and l["state"] == "review" and l["state_reason"] == "no_count_time"
    assert l["diff"] is None and l["final_qty"] is None
    bad = _approve(admin, st["id"])                                               # مفيش سطر سليم: مرفوض ومفيش حاجة اتغيّرت
    assert bad.status_code == 409
    assert admin.get(f"/api/stocktakes/{st['id']}").json()["stocktake"]["status"] == "review"
    assert _qty(admin, p, a) == 4


def test_excel_import_with_declared_count_time_is_trusted_and_maps_to_the_ledger(admin, session_factory):
    """وقت العد المعلن بيتحوّل لـ cutoff من وقت الحركات: بيع قبل الوقت يحدّث المتوقع، وبيع بعده يتراعى في النهائي."""
    wh, a, p, st, line = _setup(admin)
    _sell(admin, p, a, 1)
    _sell(admin, p, a, 2)
    base = now_cairo()
    s = session_factory()
    s.execute(update(models.Stocktake).where(models.Stocktake.id == st["id"]).values(created_at=base - timedelta(hours=1)))
    movs = s.query(models.StockMovement).filter_by(product_id=p["id"], kind="out").order_by(models.StockMovement.seq).all()
    for m, mins in zip(movs, (50, 10)):                                          # البيعة الأولى قبل وقت العد، التانية بعده
        s.execute(update(models.StockMovement).where(models.StockMovement.id == m.id).values(created_at=base - timedelta(minutes=mins)))
    s.commit()
    s.close()
    declared = (base - timedelta(minutes=30)).replace(microsecond=0)
    data = _xlsx([{"رقم السطر": line["line_id"], "الكمية المعدودة": 3}])
    r = admin.post(f"/api/stocktakes/{st['id']}/import", data={"declared_count_at": declared.isoformat()}, files={"file": ("s.xlsx", data, XLSX)})
    assert r.status_code == 200 and r.json()["applied"] == 1, r.text
    l = _line(admin, st["id"], p["id"])
    assert (l["expected_qty"], l["diff"], l["out_before_count"], l["out_after_count"], l["final_qty"]) == (3, 0, 1, 2, 1)
    assert l["count_source"] == "declared" and l["state"] == "ready"
    assert _approve(admin, st["id"]).status_code == 200 and _qty(admin, p, a) == 1


def test_declared_count_time_must_be_inside_the_session(admin):
    wh, a, p, st, line = _setup(admin)
    early = (now_cairo() - timedelta(days=2)).isoformat()
    late = (now_cairo() + timedelta(hours=2)).isoformat()
    assert _count(admin, st["id"], line["line_id"], 4, declared_count_at=early).status_code == 400
    assert _count(admin, st["id"], line["line_id"], 4, declared_count_at=late).status_code == 400


def _craft_times(session_factory, st_id, pid, base, minutes_ago):
    s = session_factory()
    s.execute(update(models.Stocktake).where(models.Stocktake.id == st_id).values(created_at=base - timedelta(hours=2)))
    movs = s.query(models.StockMovement).filter_by(product_id=pid, kind="out").order_by(models.StockMovement.seq).all()
    for m, mins in zip(movs, minutes_ago):
        s.execute(update(models.StockMovement).where(models.StockMovement.id == m.id).values(created_at=base - timedelta(minutes=mins)))
    s.commit()
    s.close()


def test_movement_within_ten_minutes_of_declared_time_is_pending_review(admin, session_factory):
    """بيع على بعد 3 دقايق من وقت العد المعلن: مش عارفين هو قبل العد ولا بعده، فالسطر بيتعلّق ويطلب إعادة عد (±10 دقايق)."""
    wh, a, p, st, line = _setup(admin)
    _sell(admin, p, a, 1)
    base = now_cairo()
    _craft_times(session_factory, st["id"], p["id"], base, [57])          # البيعة قبل الوقت المعلن (60 دقيقة) بـ3 دقايق
    declared = (base - timedelta(minutes=60)).replace(microsecond=0)
    assert _count(admin, st["id"], line["line_id"], 3, declared_count_at=declared.isoformat()).status_code == 200
    l = _line(admin, st["id"], p["id"])
    assert l["state"] == "review" and l["state_reason"] == "movement_near_count_time"
    bad = _approve(admin, st["id"])
    assert bad.status_code == 409 and _qty(admin, p, a) == 3
    assert admin.post(f"/api/stocktakes/{st['id']}/reopen").status_code == 200
    assert _count(admin, st["id"], line["line_id"], 3, kind="recount").status_code == 200      # إعادة عد دلوقتي: مفيش شك
    assert _line(admin, st["id"], p["id"])["state"] == "ready"
    assert _approve(admin, st["id"]).status_code == 200 and _qty(admin, p, a) == 3


def test_movement_just_outside_ten_minutes_is_trusted(admin, session_factory):
    wh, a, p, st, line = _setup(admin)
    _sell(admin, p, a, 1)
    base = now_cairo()
    _craft_times(session_factory, st["id"], p["id"], base, [49])          # 11 دقيقة قبل الوقت المعلن
    declared = (base - timedelta(minutes=38)).replace(microsecond=0)
    assert _count(admin, st["id"], line["line_id"], 3, declared_count_at=declared.isoformat()).status_code == 200
    l = _line(admin, st["id"], p["id"])
    assert l["state"] == "ready" and (l["expected_qty"], l["out_before_count"]) == (3, 1)


# ---------------------------------------------------------------- الاعتماد الجزئي
def test_partial_approval_settles_sound_lines_and_keeps_doubtful_ones_pending(admin):
    wh, a, p1, st0, _ = _setup(admin, name="سليم")
    p2 = make_product(admin, "مشكوك", price=3, locations=[(a["id"], 4)])
    st = admin.post("/api/stocktakes", json={"warehouse_id": wh["id"]}).json()
    l1, l2 = _line(admin, st["id"], p1["id"], a["id"]), _line(admin, st["id"], p2["id"], a["id"])
    _count(admin, st["id"], l1["line_id"], 3)                    # عجز 1: سليم
    _count(admin, st["id"], l2["line_id"], 1)                    # عجز 3 ...
    _sell(admin, p2, a, 3)                                       # ... وبيع 3 بعد العد: التسوية هتخلّي الرصيد -2
    la = _line(admin, st["id"], p2["id"], a["id"])
    assert la["state"] == "review" and la["state_reason"] == "negative_result" and la["final_qty"] == -2
    r = _approve(admin, st["id"])
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["status"] == "review" and out["partial"] is True and out["lines_adjusted"] == 1
    assert [x["line_id"] for x in out["pending_lines"]] == [l2["line_id"]] and out["pending_lines"][0]["reason"] == "negative_result"
    assert (_qty(admin, p1, a), _qty(admin, p2, a)) == (3, 1)    # السليم اتسوّى، المشكوك فيه ما اتلمسش
    assert _line(admin, st["id"], p1["id"], a["id"])["state"] == "settled"
    # السطر المعتمد مقفول
    assert admin.post(f"/api/stocktakes/{st['id']}/reopen").status_code == 200
    assert _count(admin, st["id"], l1["line_id"], 9, kind="recount").status_code == 409
    # إعادة عدّ المشكوك فيه: دلوقتي المتوقع 1 والمعدود 1
    assert _count(admin, st["id"], l2["line_id"], 1, kind="recount").status_code == 200
    r2 = _approve(admin, st["id"])
    assert r2.status_code == 200 and r2.json()["status"] == "approved" and not r2.json()["pending_lines"]
    assert (_qty(admin, p1, a), _qty(admin, p2, a)) == (3, 1)    # مفيش خصم مزدوج


def test_negative_only_line_is_rejected_without_changing_anything(admin):
    wh, a, p, st, line = _setup(admin)
    _count(admin, st["id"], line["line_id"], 1)
    _sell(admin, p, a, 3)
    r = _approve(admin, st["id"])
    assert r.status_code == 409 and "سالب" in r.json()["detail"]
    assert _qty(admin, p, a) == 1
    assert admin.get(f"/api/stocktakes/{st['id']}").json()["stocktake"]["status"] == "review"


def test_cancel_is_refused_once_some_lines_were_settled(admin):
    wh, a, p1, st0, _ = _setup(admin, name="أ")
    p2 = make_product(admin, "ب", price=3, locations=[(a["id"], 4)])
    st = admin.post("/api/stocktakes", json={"warehouse_id": wh["id"]}).json()
    l1, l2 = _line(admin, st["id"], p1["id"], a["id"]), _line(admin, st["id"], p2["id"], a["id"])
    _count(admin, st["id"], l1["line_id"], 3)
    _count(admin, st["id"], l2["line_id"], 1)
    _sell(admin, p2, a, 3)
    assert _approve(admin, st["id"]).json()["partial"] is True
    assert admin.post(f"/api/stocktakes/{st['id']}/cancel", json={"reason": "x"}).status_code == 409


def test_legacy_line_without_snapshot_needs_a_recount(admin, session_factory):
    """سطر من جلسة اتفتحت قبل migration 0005 (من غير snapshot_seq): الاعتماد بيتمنع لحد ما يتعاد عدّه (بيتأسس من جديد)."""
    wh, a, p, st, line = _setup(admin)
    _count(admin, st["id"], line["line_id"], 3)
    s = session_factory()
    s.execute(update(models.StocktakeLine).where(models.StocktakeLine.id == line["line_id"]).values(snapshot_seq=None, cutoff_seq=None, expected_qty=None))
    s.commit()
    s.close()
    l = _line(admin, st["id"], p["id"])
    assert l["state"] == "review" and l["state_reason"] == "legacy_snapshot"
    assert _approve(admin, st["id"]).status_code == 409
    assert admin.post(f"/api/stocktakes/{st['id']}/reopen").status_code == 200
    assert _count(admin, st["id"], line["line_id"], 3, kind="recount").status_code == 200
    l = _line(admin, st["id"], p["id"])
    assert l["state"] == "ready" and (l["system_qty"], l["expected_qty"], l["diff"]) == (4, 4, -1)
    assert _approve(admin, st["id"]).status_code == 200 and _qty(admin, p, a) == 3


# ---------------------------------------------------------------- سجل الحركات (ledger)
def _ledger_vs_balances(sf):
    """مجموع الحركات = الرصيد لكل (منتج، مكان)، وأرقام seq متصلة 1..n من غير فجوات ولا تكرار."""
    s = sf()
    try:
        bal = {(p, l): round(float(q), 3) for p, l, q in s.query(models.ProductLocation.product_id, models.ProductLocation.location_id, models.ProductLocation.quantity)}
        led, seqs = defaultdict(float), defaultdict(list)
        for p, l, seq, d in s.query(models.StockMovement.product_id, models.StockMovement.location_id, models.StockMovement.seq, models.StockMovement.delta):
            led[(p, l)] += float(d)
            seqs[(p, l)].append(seq)
        for k in set(bal) | set(led):
            assert round(led.get(k, 0.0), 3) == bal.get(k, 0.0), f"{k}: ledger {led.get(k)} != balance {bal.get(k)}"
        for k, ss in seqs.items():
            assert sorted(ss) == list(range(1, len(ss) + 1)), f"{k}: seq not contiguous {sorted(ss)}"
    finally:
        s.rollback()
        s.close()


# ---------------------------------------------------------------- تزامن حقيقي (SQLite أو MySQL حسب TEST_DATABASE_URL)
def _ledger_rows(sf, pid, lid):
    s = sf()
    try:
        return [(m.seq, float(m.delta)) for m in s.query(models.StockMovement).filter_by(product_id=pid, location_id=lid).order_by(models.StockMovement.seq)]
    finally:
        s.rollback()
        s.close()


def test_concurrent_sales_and_counts_keep_expected_and_final_consistent(admin, login, session_factory):
    wh, a, p, st, line = _setup(admin, qty=400)
    seller, counter = login("admin1", create=False), login("admin1", create=False)
    sold = []

    def sell():
        for _ in range(40):
            r = seller.post("/api/stock/out", json={"items": [{"product_id": p["id"], "quantity": 1, "location_id": a["id"]}]})
            sold.append(r.status_code)

    def count():
        for i in range(20):
            r = counter.put(f"/api/stocktakes/{st['id']}/counts", json={"counts": [{"line_id": line["line_id"], "counted_qty": 300 + i, "kind": "recount"}]})
            assert r.status_code == 200, r.text

    ts = [threading.Thread(target=sell), threading.Thread(target=count)]
    [t.start() for t in ts]
    [t.join(120) for t in ts]
    ok = sum(1 for s in sold if s in (200, 201))
    assert ok == 40
    s = session_factory()
    row = s.get(models.StocktakeLine, line["line_id"])
    snap, cut, exp, sysq = row.snapshot_seq, row.cutoff_seq, float(row.expected_qty), float(row.system_qty)
    s.close()
    rows = _ledger_rows(session_factory, p["id"], a["id"])
    assert [r[0] for r in rows] == list(range(1, 42))                                  # 1 = الرصيد الابتدائي + 40 بيعة: seq متصلة، مفيش حركة ضاعت ولا اتكررت
    assert exp == pytest.approx(sysq + sum(d for q, d in rows if snap < q <= cut))      # المتوقع وقت العد = لقطة + الحركات لحد الـ cutoff
    l = _line(admin, st["id"], p["id"])
    assert l["final_qty"] == pytest.approx(l["counted_qty"] + sum(d for q, d in rows if q > cut))
    assert _approve(admin, st["id"]).status_code == 200
    assert _qty(admin, p, a) == pytest.approx(l["final_qty"])
    _ledger_vs_balances(session_factory)


def test_sales_during_approval_are_never_lost(admin, login, session_factory):
    wh, a, p, st, line = _setup(admin, qty=100)
    _count(admin, st["id"], line["line_id"], 90)                                       # عجز 10
    admin.post(f"/api/stocktakes/{st['id']}/submit")
    seller = login("admin1", create=False)
    sold, res = [], {}

    def sell():
        for _ in range(20):
            sold.append(seller.post("/api/stock/out", json={"items": [{"product_id": p["id"], "quantity": 1, "location_id": a["id"]}]}).status_code)

    def approve():
        res["r"] = admin.post(f"/api/stocktakes/{st['id']}/approve")

    ts = [threading.Thread(target=sell), threading.Thread(target=approve)]
    [t.start() for t in ts]
    [t.join(120) for t in ts]
    assert res["r"].status_code == 200
    ok = sum(1 for s in sold if s in (200, 201))
    assert ok == 20 and _qty(admin, p, a) == 100 - 10 - ok                             # التسوية والبيع الاتنين اتحسبوا مرة واحدة
    _ledger_vs_balances(session_factory)


def test_two_parallel_approvals_settle_once(admin, login, session_factory):
    wh, a, p, st, line = _setup(admin)
    _count(admin, st["id"], line["line_id"], 3)
    admin.post(f"/api/stocktakes/{st['id']}/submit")
    c2 = login("admin1", create=False)
    out = [None, None]
    bar = threading.Barrier(2)

    def go(i, c):
        bar.wait()
        out[i] = c.post(f"/api/stocktakes/{st['id']}/approve").status_code

    ts = [threading.Thread(target=go, args=(0, admin)), threading.Thread(target=go, args=(1, c2))]
    [t.start() for t in ts]
    [t.join(60) for t in ts]
    assert sorted(out) == [200, 409], out
    assert _qty(admin, p, a) == 3
    _ledger_vs_balances(session_factory)
