"""
آخر سعر شراء كافتراضي في إذن الإضافة (الوارد) فقط.

القواعد:
- لو سعر الشراء اتساب فاضي (غير موجود أو null) والمنتج ليه شراء سابق: السيرفر بيحط آخر سعر شراء (أحدث إذن completed، سعر > 0، بترتيب التسجيل)
  عند الحفظ (مش عرض بس). أي قيمة صريحة، حتى صفر، مبتتغيّرش أبدًا.
- مفيش شراء سابق: السعر بيفضل null = طبقة «بدون تكلفة» (التعبئة اللاحقة مع audit قرار مرحلة FIFO الجاية، مش هنا).
- إذون الصرف مش متأثرة. وأي رقم تكلفة مبيتكشفش لدور من غير finance.view (لا في الردود ولا في endpoint البحث).
"""
import pytest
from sqlalchemy import select

from app import models

from .helpers import make_location, make_product, make_warehouse

UNSET = object()


def _setup(c, name="شراء", price=50):
    wh = make_warehouse(c)
    loc = make_location(c, warehouse_id=wh["id"], code="A1")
    return loc, make_product(c, name, price=price, locations=[(loc["id"], 0)])


def _in(c, p, loc, price=UNSET, qty=1, **extra):
    item = {"product_id": p["id"], "quantity": qty, "location_id": loc["id"]}
    if price is not UNSET:
        item["unit_price"] = price
    r = c.post("/api/stock/in", json={"items": [item], **extra})
    assert r.status_code in (200, 201), r.text
    return r.json()


def _stored(sf, product_id):
    """الأسعار المتخزّنة فعلًا في الـ DB (مش اللي بيترد للمستخدم)."""
    s = sf()
    try:
        return [(float(u) if u is not None else None) for (u,) in s.execute(
            select(models.StockInItem.unit_price).where(models.StockInItem.product_id == product_id).order_by(models.StockInItem.id))]
    finally:
        s.rollback()
        s.close()


# ---------------------------------------------------------------- فاضي + فيه سعر سابق
@pytest.mark.parametrize("empty", [UNSET, None])
def test_empty_price_takes_the_last_purchase_price_and_it_is_stored(admin, session_factory, empty):
    loc, p = _setup(admin)
    _in(admin, p, loc, 12.5)
    inv = _in(admin, p, loc, empty, qty=2)
    assert inv["items"][0]["unit_price"] == 12.5 and inv["total_value"] == 25.0         # اتحط فعلًا (والإجمالي اتحسب بيه)
    assert _stored(session_factory, p["id"]) == [12.5, 12.5]
    assert _in(admin, p, loc, 15)["items"][0]["unit_price"] == 15.0
    assert _in(admin, p, loc, empty)["items"][0]["unit_price"] == 15.0                  # الأحدث هو اللي بيتاخد
    assert _stored(session_factory, p["id"]) == [12.5, 12.5, 15.0, 15.0]


def test_voided_invoices_and_zero_or_missing_prices_are_not_a_last_price(admin, session_factory):
    loc, p = _setup(admin)
    _in(admin, p, loc, 12)
    wrong = _in(admin, p, loc, 30)
    assert admin.post(f"/api/stock/in/{wrong['id']}/void", json={"reason": "غلطة إدخال"}).status_code == 200
    _in(admin, p, loc, 0)                                                              # صفر صريح: مش سعر شراء حقيقي للافتراضي
    _in(admin, p, loc)                                                                 # ومن غير سعر (اتحط 12 تلقائيًا من الأول)
    assert _in(admin, p, loc)["items"][0]["unit_price"] == 12.0                        # الملغي (30) والصفر مش بيتاخدوا


def test_each_product_uses_its_own_last_price_and_lines_do_not_copy_each_other(admin, session_factory):
    loc, a = _setup(admin, "أ")
    b = make_product(admin, "ب", price=5, locations=[(loc["id"], 0)])
    _in(admin, a, loc, 10)
    _in(admin, b, loc, 20)
    r = admin.post("/api/stock/in", json={"items": [
        {"product_id": a["id"], "quantity": 1, "location_id": loc["id"]},
        {"product_id": b["id"], "quantity": 1, "location_id": loc["id"]},
        {"product_id": a["id"], "quantity": 1, "location_id": loc["id"], "unit_price": 99},     # صريح: مبيتنقلش لسطر تاني
        {"product_id": a["id"], "quantity": 1, "location_id": loc["id"]}]})
    assert r.status_code in (200, 201), r.text
    assert [i["unit_price"] for i in r.json()["items"]] == [10.0, 20.0, 99.0, 10.0]


# ---------------------------------------------------------------- فاضي + مفيش تاريخ
def test_empty_price_without_history_stays_empty_no_cost_layer(admin, session_factory):
    loc, p = _setup(admin)
    inv = _in(admin, p, loc)
    assert inv["items"][0]["unit_price"] is None and inv["total_value"] == 0.0
    assert _stored(session_factory, p["id"]) == [None]
    assert admin.get(f"/api/stock/in/last-price/{p['id']}").json()["last_purchase_price"] is None


def test_a_product_created_with_stock_but_no_purchase_has_no_last_price(admin, session_factory):
    wh = make_warehouse(admin)
    loc = make_location(admin, warehouse_id=wh["id"], code="A1")
    p = make_product(admin, "افتتاحي", price=9, locations=[(loc["id"], 5)])                # رصيد ابتدائي: مش شراء
    assert admin.get(f"/api/stock/in/last-price/{p['id']}").json()["last_purchase_price"] is None
    assert _in(admin, p, loc)["items"][0]["unit_price"] is None


# ---------------------------------------------------------------- قيمة صريحة
@pytest.mark.parametrize("explicit", [20, 0, 0.01])
def test_explicit_price_is_never_replaced_even_zero(admin, session_factory, explicit):
    loc, p = _setup(admin)
    _in(admin, p, loc, 12.5)
    inv = _in(admin, p, loc, explicit)
    assert inv["items"][0]["unit_price"] == float(explicit)
    assert _stored(session_factory, p["id"])[-1] == float(explicit)


# ---------------------------------------------------------------- الإعادة (idempotency) وإذون الصرف
def test_replayed_request_returns_the_stored_invoice_not_a_recomputed_price(admin, session_factory):
    loc, p = _setup(admin)
    _in(admin, p, loc, 12.5)
    body = {"items": [{"product_id": p["id"], "quantity": 1, "location_id": loc["id"]}], "idempotency_key": "key-last-price-1"}
    first = admin.post("/api/stock/in", json=body).json()
    _in(admin, p, loc, 99)                                                              # شراء أحدث بعد كده
    again = admin.post("/api/stock/in", json=body)
    assert again.json()["id"] == first["id"] and again.json()["items"][0]["unit_price"] == 12.5


def test_sales_invoices_are_not_affected(admin):
    loc, p = _setup(admin, price=50)
    _in(admin, p, loc, 12.5, qty=5)
    r = admin.post("/api/stock/out", json={"items": [{"product_id": p["id"], "quantity": 1, "location_id": loc["id"]}]})
    assert r.status_code in (200, 201) and r.json()["items"][0]["unit_price"] == 50.0   # سعر البيع، مش سعر الشراء


# ---------------------------------------------------------------- عدم تسريب التكلفة
def test_cost_is_not_exposed_to_roles_without_finance_view(admin, login, session_factory):
    loc, p = _setup(admin)
    _in(admin, p, loc, 12.5)
    clerk = login("clerk", ["stock_in.create", "invoices.view"])                        # بيسجل وارد ويشوف المستندات، من غير finance.view
    inv = clerk.post("/api/stock/in", json={"items": [{"product_id": p["id"], "quantity": 2, "location_id": loc["id"]}]})
    assert inv.status_code in (200, 201), inv.text
    body = inv.json()
    assert body["items"][0]["unit_price"] is None and body["total_value"] is None       # الرد من غير أي تكلفة
    assert _stored(session_factory, p["id"])[-1] == 12.5                                 # بس السيرفر سجّلها داخليًا (الافتراضي بيحصل لكل الأدوار)
    detail = clerk.get(f"/api/stock/in/{body['id']}").json()
    assert detail["items"][0]["unit_price"] is None and detail["total_value"] is None
    listing = clerk.get("/api/stock/in").json()
    assert all(i["total_value"] is None for i in listing["items"])
    assert clerk.get(f"/api/stock/in/last-price/{p['id']}").status_code == 403           # endpoint البحث: finance.view بس
    assert "12.5" not in clerk.get(f"/api/stock/in/last-price/{p['id']}").text
    assert "12.5" not in clerk.get(f"/api/products/{p['id']}").text                       # وبيانات المنتج مفيهاش سعر الشراء


def test_last_price_endpoint_for_finance_roles_and_unknown_product(admin, login):
    loc, p = _setup(admin)
    _in(admin, p, loc, 12.5)
    boss = login("boss", ["finance.view", "products.view"])
    r = boss.get(f"/api/stock/in/last-price/{p['id']}")
    assert r.status_code == 200 and r.json()["last_purchase_price"] == 12.5
    assert admin.get("/api/stock/in/last-price/999999").status_code == 404
    anon_like = login("nobody", ["products.view"])
    assert anon_like.get(f"/api/stock/in/last-price/{p['id']}").status_code == 403
