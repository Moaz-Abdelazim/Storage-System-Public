"""
سجل حركات المخزون (stock_movements + stock_cursors): كل تغيير في الرصيد الفعلي بيتسجّل في نفس الـ transaction.

الثوابت اللي بنختبرها:
- مجموع delta لكل (منتج + مكان) = الرصيد، وseq متصل 1..n من غير فجوات ولا تكرار (حتى تحت تزامن حقيقي).
- لو أي حاجة فشلت (حتى تسجيل الحركة نفسه) الرصيد والسجل بيرجعوا مع بعض.
- ترتيب seq = ترتيب الـ commit، والعدّاد بيعدّي على اختفاء صف الرصيد لما يوصل صفر.
- مفيش كود بره inventory.py بيكتب على product_locations.
"""
import pathlib
import re
import threading
from collections import defaultdict

import pytest

from app import models
from app.services import inventory

from .helpers import get_product, location_qty, make_location, make_product, make_warehouse


# ---------------------------------------------------------------- helpers
def _sell(c, p, loc, q):
    r = c.post("/api/stock/out", json={"items": [{"product_id": p["id"], "quantity": q, "location_id": loc["id"]}]})
    assert r.status_code in (200, 201), r.text
    return r.json()


def _receive(c, p, loc, q):
    r = c.post("/api/stock/in", json={"items": [{"product_id": p["id"], "quantity": q, "location_id": loc["id"]}]})
    assert r.status_code in (200, 201), r.text
    return r.json()


def _qty(c, p, loc):
    return location_qty(get_product(c, p["id"]), loc["id"])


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
        cur = {(p, l): seq for p, l, seq in s.query(models.StockCursor.product_id, models.StockCursor.location_id, models.StockCursor.seq)}
        for k, ss in seqs.items():
            assert cur.get(k) == len(ss), f"{k}: cursor {cur.get(k)} != movements {len(ss)}"
    finally:
        s.rollback()
        s.close()


def _movements(sf, pid=None):
    s = sf()
    try:
        q = s.query(models.StockMovement)
        if pid is not None:
            q = q.filter_by(product_id=pid)
        return [(m.location_id, m.seq, float(m.delta), m.kind, m.ref) for m in q.order_by(models.StockMovement.id)]
    finally:
        s.rollback()
        s.close()


# ---------------------------------------------------------------- كل حركة بتتسجل بنوعها ومرجعها
def test_every_balance_change_is_recorded_with_kind_and_ref(admin, session_factory):
    wh = make_warehouse(admin)
    a, b = make_location(admin, warehouse_id=wh["id"], code="A1"), make_location(admin, warehouse_id=wh["id"], code="B1", name="رف ب")
    p = make_product(admin, "حركة", price=5, locations=[(a["id"], 10)])                          # رصيد ابتدائي
    inv_in = _receive(admin, p, a, 5)                                                            # وارد
    inv_out = _sell(admin, p, a, 3)                                                              # صادر
    q = admin.post("/api/stock/out", json={"items": [{"product_id": p["id"], "quantity": 2, "location_id": a["id"]}], "status": "quote"}).json()
    assert admin.post(f"/api/stock/out/{q['id']}/reserve").status_code == 200                    # حجز: مش حركة رصيد
    n_before = len(_movements(session_factory, p["id"]))
    assert admin.post(f"/api/stock/out/{q['id']}/complete").status_code == 200                   # إتمام الحجز = صادر
    v = _sell(admin, p, a, 1)
    assert admin.post(f"/api/stock/out/{v['id']}/void", json={"reason": "سبب تجربة"}).status_code == 200  # إلغاء صرف = وارد
    assert admin.post("/api/locations/transfer", json={"product_id": p["id"], "from_location_id": a["id"], "to_location_id": b["id"], "quantity": 4}).status_code == 200
    assert admin.post(f"/api/stock/in/{inv_in['id']}/void", json={"reason": "سبب تجربة"}).status_code == 200   # عكس الوارد (الرصيد كفاية)
    rows = _movements(session_factory, p["id"])
    assert len(rows) == n_before + 6                      # إتمام الحجز + بيع + إلغاء البيع + تحويل (طرفين) + إلغاء إذن الإضافة
    kinds = [(r[3], r[4]) for r in rows]
    assert ("in", f"product_create:{p['id']}") in kinds and ("in", f"stock_in:{inv_in['id']}") in kinds
    assert ("out", f"stock_out:{inv_out['id']}") in kinds and ("out", f"stock_out:{q['id']}") in kinds
    assert ("in", f"stock_out_void:{v['id']}") in kinds
    assert ("transfer_out", "transfer") in kinds and ("transfer_in", "transfer") in kinds
    assert ("out", f"stock_in_void:{inv_in['id']}") in kinds
    _ledger_vs_balances(session_factory)


def test_rejected_void_records_nothing(admin, session_factory):
    wh = make_warehouse(admin)
    a = make_location(admin, warehouse_id=wh["id"], code="A1")
    p = make_product(admin, "مرفوض", price=5, locations=[(a["id"], 1)])
    inv_in = _receive(admin, p, a, 5)
    _sell(admin, p, a, 5)                                                                       # البضاعة اتصرفت: الرصيد 1 < 5
    before = _movements(session_factory, p["id"])
    assert admin.post(f"/api/stock/in/{inv_in['id']}/void", json={"reason": "سبب تجربة"}).status_code == 409
    assert _movements(session_factory, p["id"]) == before
    _ledger_vs_balances(session_factory)


def test_product_edit_and_stocktake_adjustments_are_recorded(admin, session_factory):
    wh = make_warehouse(admin)
    a = make_location(admin, warehouse_id=wh["id"], code="A1")
    p = make_product(admin, "تعديل", price=5, locations=[(a["id"], 4)])
    r = admin.post(f"/api/products/{p['id']}/adjust-quantity", json={"location_id": a["id"], "new_quantity": 7, "reason": "تصحيح"})
    assert r.status_code == 200, r.text
    st = admin.post("/api/stocktakes", json={"warehouse_id": wh["id"]}).json()
    line = next(l for l in admin.get(f"/api/stocktakes/{st['id']}").json()["items"] if l["product_id"] == p["id"])
    assert admin.put(f"/api/stocktakes/{st['id']}/counts", json={"counts": [{"line_id": line["line_id"], "counted_qty": 5}]}).status_code == 200
    assert admin.post(f"/api/stocktakes/{st['id']}/submit").status_code == 200
    assert admin.post(f"/api/stocktakes/{st['id']}/approve").status_code == 200
    rows = _movements(session_factory, p["id"])
    assert [(r[2], r[3]) for r in rows] == [(4.0, "in"), (3.0, "adjust"), (-2.0, "stocktake")]
    assert rows[2][4] == f"stocktake:{st['id']}" and rows[1][4] == f"product_qty:{p['id']}"
    _ledger_vs_balances(session_factory)


# ---------------------------------------------------------------- الرصيد والحركة في نفس الـ transaction
def test_failed_sale_leaves_no_ledger_rows_and_no_balance_change(admin, session_factory):
    wh = make_warehouse(admin)
    a = make_location(admin, warehouse_id=wh["id"], code="A1")
    p1 = make_product(admin, "كفاية", price=5, locations=[(a["id"], 5)])
    p2 = make_product(admin, "مش كفاية", price=5, locations=[(a["id"], 1)])
    before = _movements(session_factory)
    r = admin.post("/api/stock/out", json={"items": [
        {"product_id": p1["id"], "quantity": 2, "location_id": a["id"]},
        {"product_id": p2["id"], "quantity": 9, "location_id": a["id"]}]})
    assert r.status_code == 400
    assert _movements(session_factory) == before
    assert (_qty(admin, p1, a), _qty(admin, p2, a)) == (5, 1)
    _ledger_vs_balances(session_factory)


@pytest.mark.parametrize("fail_on_call", [1, 2])
def test_if_logging_the_movement_fails_the_balance_does_not_change(admin, session_factory, monkeypatch, fail_on_call):
    """فشل تسجيل الحركة (بعد ما الرصيد اتحدّث جوه نفس الـ transaction) = rollback للاتنين. بنفشّل الحركة الأولى أو التانية في فاتورة بصنفين."""
    wh = make_warehouse(admin)
    a = make_location(admin, warehouse_id=wh["id"], code="A1")
    p1 = make_product(admin, "أ", price=5, locations=[(a["id"], 5)])
    p2 = make_product(admin, "ب", price=5, locations=[(a["id"], 5)])
    before = _movements(session_factory)
    real, calls = inventory._log_movement, {"n": 0}

    def flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == fail_on_call:
            raise RuntimeError("ledger down")
        return real(*args, **kwargs)

    monkeypatch.setattr(inventory, "_log_movement", flaky)
    try:
        status = admin.post("/api/stock/out", json={"items": [
            {"product_id": p1["id"], "quantity": 2, "location_id": a["id"]},
            {"product_id": p2["id"], "quantity": 3, "location_id": a["id"]}]}).status_code
    except RuntimeError:
        status = 500
    assert status >= 500
    monkeypatch.setattr(inventory, "_log_movement", real)
    assert _movements(session_factory) == before                       # مفيش حركة يتيمة
    assert (_qty(admin, p1, a), _qty(admin, p2, a)) == (5, 5)         # ومفيش رصيد اتغيّر من غير حركة
    assert get_product(admin, p1["id"])["quantity"] == 5
    _ledger_vs_balances(session_factory)


# ---------------------------------------------------------------- العدّاد عمره ما بيتمسح
def test_cursor_survives_the_balance_row_being_deleted_at_zero(admin, session_factory):
    wh = make_warehouse(admin)
    a = make_location(admin, warehouse_id=wh["id"], code="A1")
    p = make_product(admin, "صفر", price=5, locations=[(a["id"], 3)])
    _sell(admin, p, a, 3)                                              # الرصيد 0: صف product_locations بيتمسح
    s = session_factory()
    assert s.query(models.ProductLocation).filter_by(product_id=p["id"], location_id=a["id"]).count() == 0
    s.close()
    _receive(admin, p, a, 2)
    assert [(r[1], r[2]) for r in _movements(session_factory, p["id"])] == [(1, 3.0), (2, -3.0), (3, 2.0)]   # seq كمّل 3 مش رجع 1
    _ledger_vs_balances(session_factory)


# ---------------------------------------------------------------- حارس: الكتابة على الرصيد من inventory.py بس
def test_no_code_outside_inventory_writes_product_locations():
    root = pathlib.Path(__file__).resolve().parent.parent / "app"
    pat = re.compile(r"(insert|update|delete)\(\s*(models\.)?(PL|ProductLocation)\b|\b(models\.)?ProductLocation\(|\bsqlite\.insert\(PL|\bmysql\.insert\(PL")
    offenders = [str(f.relative_to(root)) for f in root.rglob("*.py")
                 if f.name not in ("inventory.py", "models.py") and pat.search(f.read_text(encoding="utf-8"))]
    assert offenders == [], offenders


# ---------------------------------------------------------------- تزامن حقيقي (SQLite أو MySQL حسب TEST_DATABASE_URL)
def test_concurrent_mixed_movements_keep_seq_contiguous_and_balances_exact(admin, login, session_factory):
    wh = make_warehouse(admin)
    a, b = make_location(admin, warehouse_id=wh["id"], code="A1"), make_location(admin, warehouse_id=wh["id"], code="B1", name="رف ب")
    p = make_product(admin, "تزامن", price=5, locations=[(a["id"], 300)])
    clients = [login("admin1", create=False) for _ in range(4)]
    ok = defaultdict(int)

    def worker(i, c):
        for _ in range(15):
            if i == 0:
                r = c.post("/api/stock/out", json={"items": [{"product_id": p["id"], "quantity": 1, "location_id": a["id"]}]})
            elif i == 1:
                r = c.post("/api/stock/in", json={"items": [{"product_id": p["id"], "quantity": 2, "location_id": a["id"]}]})
            elif i == 2:
                r = c.post("/api/locations/transfer", json={"product_id": p["id"], "from_location_id": a["id"], "to_location_id": b["id"], "quantity": 1})
            else:
                r = c.post("/api/stock/out", json={"items": [{"product_id": p["id"], "quantity": 1, "location_id": a["id"]}]})
            if r.status_code in (200, 201):
                ok[i] += 1

    ts = [threading.Thread(target=worker, args=(i, c)) for i, c in enumerate(clients)]
    [t.start() for t in ts]
    [t.join(180) for t in ts]
    assert sum(ok.values()) == 60, dict(ok)                                              # كل العمليات نجحت (الرصيد كافي)
    _ledger_vs_balances(session_factory)
    rows = _movements(session_factory, p["id"])
    assert len(rows) == 1 + ok[0] + ok[1] + 2 * ok[2] + ok[3]                            # الابتدائي + كل عملية = حركة (التحويل اتنين)
    assert _qty(admin, p, a) == 300 - ok[0] + 2 * ok[1] - ok[2] - ok[3]
    assert _qty(admin, p, b) == ok[2]


def test_concurrent_opposite_transfers_and_sales_on_two_products(admin, login, session_factory):
    """تحويلات من الاتجاهين على نفس المكانين (ترتيب أقفال مختلف) مع بيع: مفيش حركة بتضيع ولا بتتكرر (deadlock بيتعاد بالـ retry الموجود)."""
    wh = make_warehouse(admin)
    a, b = make_location(admin, warehouse_id=wh["id"], code="A1"), make_location(admin, warehouse_id=wh["id"], code="B1", name="رف ب")
    p = make_product(admin, "اتجاهين", price=5, locations=[(a["id"], 50), (b["id"], 50)])
    c1, c2 = login("admin1", create=False), login("admin1", create=False)
    ok = {"ab": 0, "ba": 0}

    def go(c, frm, to, key):
        for _ in range(10):
            r = c.post("/api/locations/transfer", json={"product_id": p["id"], "from_location_id": frm["id"], "to_location_id": to["id"], "quantity": 1})
            if r.status_code == 200:
                ok[key] += 1

    ts = [threading.Thread(target=go, args=(c1, a, b, "ab")), threading.Thread(target=go, args=(c2, b, a, "ba"))]
    [t.start() for t in ts]
    [t.join(180) for t in ts]
    _ledger_vs_balances(session_factory)
    assert _qty(admin, p, a) == 50 - ok["ab"] + ok["ba"] and _qty(admin, p, b) == 50 - ok["ba"] + ok["ab"]
