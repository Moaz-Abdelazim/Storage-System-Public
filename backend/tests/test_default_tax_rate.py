"""
نسبة الضريبة الافتراضية (إعداد) وخيار «الضريبة الافتراضية» وقت إنشاء/تعديل إذن الصرف.

- الإعداد: GET لأي دور بيعمل إذن صرف (أو بيضبط الإعدادات)، PUT بـ settings.company بس. 0..100، فاضي/0 = مفيش افتراضي. بيتسجل في الـ audit.
- tax_type="default" في إذن الصرف بيتحلّ **وقت الحفظ** لنسبة % ثابتة على المستند: تغيير الإعداد بعدين مبيغيّرش مستندات قديمة.
- الضريبة محتاجة stock_out.discount زي ما كانت: الخيار الافتراضي مينفعش يتحايل بيه على الصلاحية.
"""
import pytest

from app import models

from .helpers import make_location, make_product, make_warehouse


def _setup(c, qty=10, price=10):
    wh = make_warehouse(c)
    loc = make_location(c, warehouse_id=wh["id"], code="A1")
    return loc, make_product(c, "ضريبة", price=price, locations=[(loc["id"], qty)])


def _out(c, p, loc, **extra):
    body = {"items": [{"product_id": p["id"], "quantity": 2, "location_id": loc["id"]}], **extra}
    return c.post("/api/stock/out", json=body)


def _set(c, rate):
    return c.put("/api/settings/default-tax-rate", json={"default_tax_rate": rate})


# ---------------------------------------------------------------- الإعداد
def test_default_tax_rate_is_unset_until_configured_and_can_be_cleared(admin):
    assert admin.get("/api/settings/default-tax-rate").json() == {"default_tax_rate": None}
    r = _set(admin, 14)
    assert r.status_code == 200 and r.json() == {"default_tax_rate": 14.0}
    assert admin.get("/api/settings/default-tax-rate").json() == {"default_tax_rate": 14.0}
    assert _set(admin, 14.5).json() == {"default_tax_rate": 14.5}
    assert _set(admin, None).json() == {"default_tax_rate": None}          # فاضي = مسح
    _set(admin, 14)
    assert _set(admin, 0).json() == {"default_tax_rate": None}             # 0% مش نسبة افتراضية: بتتمسح


@pytest.mark.parametrize("bad", [-1, 100.01, 250, "abc"])
def test_default_tax_rate_validation(admin, bad):
    assert _set(admin, bad).status_code in (400, 422)
    assert admin.get("/api/settings/default-tax-rate").json() == {"default_tax_rate": None}


def test_default_tax_rate_permissions(admin, login):
    cfg = login("cfg", ["settings.company"])
    seller = login("seller", ["stock_out.create"])
    quoter = login("quoter", ["stock_out.quote"])
    viewer = login("viewer", ["products.view"])
    assert _set(cfg, 14).status_code == 200
    assert _set(seller, 5).status_code == 403 and _set(viewer, 5).status_code == 403          # التعديل: settings.company بس
    for c in (seller, quoter, cfg):                                                           # القراءة: اللي بيعمل إذن صرف أو بيضبط الإعدادات
        assert c.get("/api/settings/default-tax-rate").json() == {"default_tax_rate": 14.0}
    assert viewer.get("/api/settings/default-tax-rate").status_code == 403


def test_changing_the_default_is_audited(admin, session_factory):
    s = session_factory()
    before = s.query(models.AuditLog).count()
    s.close()
    _set(admin, 14)
    s = session_factory()
    assert s.query(models.AuditLog).count() == before + 1
    s.close()


# ---------------------------------------------------------------- خيار «الضريبة الافتراضية» في إذن الصرف
def test_default_tax_option_resolves_to_a_fixed_percent_on_the_invoice(admin):
    loc, p = _setup(admin)
    _set(admin, 14)
    r = _out(admin, p, loc, tax_type="default")
    assert r.status_code in (200, 201), r.text
    inv = r.json()
    assert (inv["tax_type"], inv["tax_value"]) == ("percent", 14.0)
    assert (inv["tax_amount"], inv["grand_total"]) == (2.8, 22.8)              # 2 × 10 = 20 + 14%
    _set(admin, 5)                                                            # تغيير الإعداد بعد كده...
    again = admin.get(f"/api/stock/out/{inv['id']}").json()
    assert (again["tax_type"], again["tax_value"], again["tax_amount"]) == ("percent", 14.0, 2.8)   # ...مبيغيّرش المستند القديم


def test_default_tax_option_without_a_configured_default_is_rejected(admin):
    loc, p = _setup(admin)
    r = _out(admin, p, loc, tax_type="default")
    assert r.status_code == 400 and "افتراضية" in r.json()["detail"]
    assert admin.get(f"/api/products/{p['id']}").json()["quantity"] == 10      # مفيش صرف حصل


def test_default_option_cannot_carry_an_explicit_value(admin):
    loc, p = _setup(admin)
    _set(admin, 14)
    assert _out(admin, p, loc, tax_type="default", tax_value=5).status_code == 400


def test_explicit_percent_still_works_and_is_independent_of_the_default(admin):
    loc, p = _setup(admin)
    _set(admin, 14)
    inv = _out(admin, p, loc, tax_type="percent", tax_value=10).json()
    assert (inv["tax_value"], inv["tax_amount"]) == (10.0, 2.0)


def test_default_tax_needs_the_discount_permission_like_any_tax(admin, login):
    """الخيار الافتراضي مينفعش يتجاوز صلاحية الضريبة: من غير stock_out.discount = 403 ومفيش صرف."""
    loc, p = _setup(admin)
    _set(admin, 14)
    seller = login("seller", ["stock_out.create"])
    assert _out(seller, p, loc, tax_type="percent", tax_value=14).status_code == 403
    assert _out(seller, p, loc, tax_type="default").status_code == 403
    assert admin.get(f"/api/products/{p['id']}").json()["quantity"] == 10
    boss = login("boss", ["stock_out.create", "stock_out.discount"])
    assert _out(boss, p, loc, tax_type="default").status_code in (200, 201)
    plain = _out(seller, p, loc)                                              # من غير ضريبة: عادي
    assert plain.status_code in (200, 201) and plain.json()["tax_amount"] == 0


def test_default_tax_option_on_quote_update(admin):
    loc, p = _setup(admin)
    _set(admin, 14)
    q = _out(admin, p, loc, status="quote").json()
    assert q["tax_amount"] == 0
    body = {"items": [{"product_id": p["id"], "quantity": 2, "location_id": loc["id"]}], "tax_type": "default"}
    r = admin.put(f"/api/stock/out/{q['id']}", json=body)
    assert r.status_code == 200, r.text
    assert (r.json()["tax_value"], r.json()["tax_amount"]) == (14.0, 2.8)
