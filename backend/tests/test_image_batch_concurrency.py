"""
دفعات الصور: التزامن (طلبين على نفس الدفعة)، رفض الإعادة (409)، استرجاع دفعة applying بعد crash (fencing)،
الدفعات القديمة (meta.json من غير صف في الـ DB)، وسلامة المسح (مفيش ملف مربوط بمنتج بيتمسح).

الاختبارات دي بتشتغل على أي DB حسب TEST_DATABASE_URL (SQLite افتراضيًا، أو MySQL للتزامن الحقيقي).
"""
import os
import threading
import time
from types import SimpleNamespace

import pytest
from sqlalchemy import delete, update

from app import models, rate_limit
from app.services import image_batches
from app.services.media_store import LocalMediaStore, get_store

from .test_image_batches import B, _png, _prod, _upload, _zip  # noqa: F401  (helpers مشتركة)

ROUNDS = int(os.getenv("IMG_RACE_ROUNDS", "12"))


# ---------------------------------------------------------------- helpers
def _mk(admin, n=3):
    """n منتجات (SKU = S0..) ودفعة فيها صورة لكل واحد. بيرجّع (products, token)."""
    rate_limit.reset_all()
    prods = [_prod(admin, f"منتج{i}", sku=f"S{i}") for i in range(n)]
    batch = _upload(admin, zip_files={f"S{i}.png": _png((i * 40 % 250, 100, 200)) for i in range(n)}).json()
    assert batch["counts"]["matched"] == n
    return prods, batch["token"]


def _product_keys(sf):
    s = sf()
    try:
        return {p.sku: p.image_key for p in s.query(models.Product).all()}
    finally:
        s.rollback()
        s.close()


def _assert_consistent(sf, expect_all_attached=None):
    """مفيش منتج بيشاور على ملف مش موجود، ومفيش ملفات يتيمة على الديسك."""
    keys = _product_keys(sf)
    store = get_store()
    for sku, k in keys.items():
        if k:
            assert store.exists(k, "main.webp") and store.exists(k, "thumb.webp"), f"{sku} بيشاور على ملف اتمسح ({k})"
    assert set(store.list_keys()) == {k for k in keys.values() if k}, "في ملفات يتيمة أو ناقصة على الديسك"
    if expect_all_attached is not None:
        assert all(bool(k) for k in keys.values()) is expect_all_attached


def _uid(sf, username="admin1"):
    s = sf()
    try:
        return s.query(models.User).filter_by(username=username).one().id
    finally:
        s.rollback()
        s.close()


def _row(sf, token):
    s = sf()
    try:
        r = s.get(models.ImageBatch, token)
        return None if r is None else SimpleNamespace(**{c.name: getattr(r, c.name) for c in models.ImageBatch.__table__.columns})
    finally:
        s.rollback()
        s.close()


def _expire_lease(sf, token):
    s = sf()
    try:
        s.execute(update(models.ImageBatch).where(models.ImageBatch.token == token).values(lease_expires_at=image_batches._utcnow().replace(year=2000)))
        s.commit()
    finally:
        s.close()


def _drop_row(sf, token):
    """بيحاكي دفعة قديمة (قبل migration 0004): staging/meta.json موجود ومفيش صف في الجدول."""
    s = sf()
    try:
        s.execute(delete(models.ImageBatch).where(models.ImageBatch.token == token))
        s.commit()
    finally:
        s.close()


def _pause_staging_read(monkeypatch):
    """بيوقف **أول** قراءة لـ meta الدفعة (بعد ما ترجع بالبيانات) لحد ما الاختبار يسمح: بيفرض نفس تداخل الخطوات.
    (الـ endpoint بيشتغل في threadpool تابع لـ FastAPI فمينفعش نميّز الطلب باسم الـ thread، فبنعتمد على إنها أول قراءة بعد التسليح.)"""
    real = LocalMediaStore.staging_read
    reached, release = threading.Event(), threading.Event()

    def slow(self, token):
        meta = real(self, token)
        if meta is not None and not reached.is_set():
            reached.set()
            assert release.wait(30), "timeout waiting for release"
        return meta

    monkeypatch.setattr(LocalMediaStore, "staging_read", slow)
    return reached, release


def _race(clients, fn, names=None):
    """بيشغّل fn(client) في threads على نفس اللحظة (Barrier) ويرجّع النتائج."""
    bar = threading.Barrier(len(clients))
    out = [None] * len(clients)

    def go(i, c):
        bar.wait()
        out[i] = fn(c)

    ts = [threading.Thread(target=go, args=(i, c)) for i, c in enumerate(clients)]
    [t.start() for t in ts]
    [t.join(60) for t in ts]
    return out


# ---------------------------------------------------------------- إعادة المحاولة = 409
def test_retry_after_apply_is_409_and_changes_nothing(admin, session_factory):
    prods, token = _mk(admin, 2)
    r1 = admin.post(f"{B}/{token}/apply", json={})
    assert r1.status_code == 200 and r1.json()["applied"] == 2
    before = _product_keys(session_factory)
    r2 = admin.post(f"{B}/{token}/apply", json={"replace_existing": True})
    assert r2.status_code == 409, r2.text
    assert _product_keys(session_factory) == before
    _assert_consistent(session_factory, expect_all_attached=True)


def test_stale_read_cannot_clobber_a_finished_apply(admin, login, monkeypatch, session_factory):
    """نفس تداخل الخطوات في العيب: الطلب A يقرا الدفعة ويستنى، B يخلص كله، بعدين A يكمل. لازم A ما يمسحش صورة B."""
    prods, token = _mk(admin, 2)
    c2 = login("admin1", create=False)
    reached, release = _pause_staging_read(monkeypatch)
    out = {}
    ta = threading.Thread(target=lambda: out.__setitem__("A", admin.post(f"{B}/{token}/apply", json={}).status_code), name="A")
    ta.start()
    assert reached.wait(30)
    out["B"] = c2.post(f"{B}/{token}/apply", json={}).status_code
    release.set()
    ta.join(60)
    _assert_consistent(session_factory, expect_all_attached=True)       # الأول: مفيش منتج بيشاور على ملف اتمسح
    assert sorted(out.values()) == [200, 409], out


def test_stale_read_with_replace_existing_cannot_delete_the_new_file(admin, login, monkeypatch, session_factory):
    """نفس التداخل مع replace_existing (المسار اللي بيمسح old): الملف الجديد لازم يفضل موجود."""
    prods, token0 = _mk(admin, 2)
    assert admin.post(f"{B}/{token0}/apply", json={}).status_code == 200
    token = _upload(admin, zip_files={f"S{i}.png": _png((9, 9 * i + 1, 9)) for i in range(2)}).json()["token"]
    c2 = login("admin1", create=False)
    reached, release = _pause_staging_read(monkeypatch)
    out = {}
    ta = threading.Thread(target=lambda: out.__setitem__("A", admin.post(f"{B}/{token}/apply", json={"replace_existing": True}).status_code), name="A")
    ta.start()
    assert reached.wait(30)
    out["B"] = c2.post(f"{B}/{token}/apply", json={"replace_existing": True}).status_code
    release.set()
    ta.join(60)
    _assert_consistent(session_factory, expect_all_attached=True)       # الأول: مفيش منتج بيشاور على ملف اتمسح
    assert sorted(out.values()) == [200, 409], out


def test_assign_is_rejected_while_batch_is_applying(admin, login, monkeypatch, session_factory):
    prods, token = _mk(admin, 2)
    c2 = login("admin1", create=False)
    reached, release = _pause_staging_read(monkeypatch)
    out = {}
    ta = threading.Thread(target=lambda: out.__setitem__("A", admin.post(f"{B}/{token}/apply", json={}).status_code), name="A")
    ta.start()
    assert reached.wait(30)
    assert c2.put(f"{B}/{token}/items/1", json={"product_id": None}).status_code == 409
    assert c2.delete(f"{B}/{token}").status_code == 409
    release.set()
    ta.join(60)
    assert out["A"] == 200
    _assert_consistent(session_factory, expect_all_attached=True)


# ---------------------------------------------------------------- تزامن حقيقي
def test_parallel_apply_same_batch_many_rounds(admin, login, session_factory):
    clients = [admin, login("admin1", create=False), login("admin1", create=False)]
    for rnd in range(ROUNDS):
        rate_limit.reset_all()
        s = session_factory()
        s.execute(delete(models.Product))
        s.commit()
        s.close()
        for k in get_store().list_keys():
            get_store().delete(k)
        prods, token = _mk(admin, 3)
        res = _race(clients, lambda c: c.post(f"{B}/{token}/apply", json={}).status_code)
        assert sorted(res) == [200, 409, 409], f"round {rnd}: {res}"
        _assert_consistent(session_factory, expect_all_attached=True)


def test_parallel_apply_with_replace_existing(admin, login, session_factory):
    clients = [admin, login("admin1", create=False)]
    prods, token0 = _mk(admin, 3)
    assert admin.post(f"{B}/{token0}/apply", json={}).status_code == 200
    for rnd in range(max(3, ROUNDS // 3)):
        rate_limit.reset_all()
        token = _upload(admin, zip_files={f"S{i}.png": _png((rnd * 10 % 250, 9 * i + 1, 9)) for i in range(3)}).json()["token"]
        res = _race(clients, lambda c: c.post(f"{B}/{token}/apply", json={"replace_existing": True}).status_code)
        assert sorted(res) == [200, 409], f"round {rnd}: {res}"
        _assert_consistent(session_factory, expect_all_attached=True)


def test_apply_vs_discard_race_never_leaves_a_dangling_product(admin, login, session_factory):
    clients = [admin, login("admin1", create=False)]
    for rnd in range(max(4, ROUNDS // 2)):
        rate_limit.reset_all()
        s = session_factory()
        s.execute(delete(models.Product))
        s.commit()
        s.close()
        for k in get_store().list_keys():
            get_store().delete(k)
        prods, token = _mk(admin, 3)
        res = _race(clients, lambda c: c.post(f"{B}/{token}/apply", json={}).status_code if c is clients[0] else c.delete(f"{B}/{token}").status_code)
        apply_code, discard_code = res
        assert (apply_code, discard_code) in {(200, 404), (200, 409), (404, 200)}, f"round {rnd}: {res}"
        _assert_consistent(session_factory)
        assert get_store().staging_list() == []


# ---------------------------------------------------------------- استرجاع بعد crash (fencing)
def test_live_lease_blocks_takeover_and_expired_lease_allows_it(admin, session_factory):
    prods, token = _mk(admin, 2)
    uid = _uid(session_factory)
    s = session_factory()
    gen = image_batches.claim_apply(s, s.get(models.User, uid), token, False)
    s.close()
    assert gen == 1
    assert admin.post(f"{B}/{token}/apply", json={}).status_code == 409        # لسه شغّال (lease سارية)
    assert admin.delete(f"{B}/{token}").status_code == 409
    _expire_lease(session_factory, token)                                        # crash: الـ lease انتهت
    r = admin.post(f"{B}/{token}/apply", json={})
    assert r.status_code == 200 and r.json()["applied"] == 2
    row = _row(session_factory, token)
    assert row.status == "applied" and row.generation == 2
    _assert_consistent(session_factory, expect_all_attached=True)


def test_crash_recovery_fences_the_old_still_running_owner(admin, session_factory, monkeypatch):
    prods, token = _mk(admin, 3)
    uid = _uid(session_factory)
    real_item = image_batches._apply_item
    paused, resume = threading.Event(), threading.Event()
    calls = {"A": 0}

    def wrapped(*a, **kw):
        r = real_item(*a, **kw)
        if threading.current_thread().name == "A":
            calls["A"] += 1
            if calls["A"] == 1:                       # A خلّص أول منتج وبعدين "اتجمّد" (GC/شبكة/ديسك بطيء)
                paused.set()
                assert resume.wait(30)
        return r

    monkeypatch.setattr(image_batches, "_apply_item", wrapped)
    errs = {}

    def run_a():
        s = session_factory()
        try:
            image_batches.apply_batch(s, s.get(models.User, uid), token, False)
        except Exception as e:  # noqa: BLE001
            errs["A"] = e
        finally:
            s.close()

    ta = threading.Thread(target=run_a, name="A")
    ta.start()
    assert paused.wait(30)
    _expire_lease(session_factory, token)             # الـ lease بتاعة A خلصت: الطلب الجديد ياخد الدفعة
    s2 = session_factory()
    res = image_batches.apply_batch(s2, s2.get(models.User, uid), token, False)
    s2.close()
    assert res["applied"] == 3 and res["failed"] == []     # المنتج اللي A لحقه بيتحسب مطبّق (idempotent)، والباقي اتكمّل
    resume.set()
    ta.join(60)
    assert isinstance(errs.get("A"), image_batches.BatchConflict), errs      # A اتوقف ومكملش
    row = _row(session_factory, token)
    assert row.status == "applied" and row.generation == 2
    s = session_factory()
    assert s.query(models.AuditLog).filter_by(action="image_set").count() == 3      # مفيش شغل متكرر من A
    s.close()
    _assert_consistent(session_factory, expect_all_attached=True)


def test_old_owner_cannot_finalize_or_delete_after_takeover(admin, session_factory, monkeypatch):
    prods, token = _mk(admin, 2)
    uid = _uid(session_factory)
    real_fin = image_batches._finalize
    paused, resume = threading.Event(), threading.Event()

    def wrapped(*a, **kw):
        if threading.current_thread().name == "A":
            paused.set()
            assert resume.wait(30)
        return real_fin(*a, **kw)

    monkeypatch.setattr(image_batches, "_finalize", wrapped)
    errs = {}

    def run_a():
        s = session_factory()
        try:
            image_batches.apply_batch(s, s.get(models.User, uid), token, False)
        except Exception as e:  # noqa: BLE001
            errs["A"] = e
        finally:
            s.close()

    ta = threading.Thread(target=run_a, name="A")
    ta.start()
    assert paused.wait(30)                              # A طبّق كل المنتجات وواقف قبل التثبيت
    _expire_lease(session_factory, token)
    s2 = session_factory()
    res = image_batches.apply_batch(s2, s2.get(models.User, uid), token, False)
    s2.close()
    assert res["applied"] == 2
    resume.set()
    ta.join(60)
    assert isinstance(errs.get("A"), image_batches.BatchConflict)
    assert _row(session_factory, token).generation == 2
    _assert_consistent(session_factory, expect_all_attached=True)


# ---------------------------------------------------------------- دفعات قديمة (meta.json من غير صف)
def test_legacy_batch_without_row_is_adopted_and_applies(admin, session_factory):
    prods, token = _mk(admin, 2)
    _drop_row(session_factory, token)
    assert _row(session_factory, token) is None
    assert admin.get(f"{B}/{token}").status_code == 200                      # القراءة شغالة من غير صف
    r = admin.post(f"{B}/{token}/apply", json={})
    assert r.status_code == 200 and r.json()["applied"] == 2
    assert _row(session_factory, token).status == "applied"
    assert admin.post(f"{B}/{token}/apply", json={}).status_code == 409
    _assert_consistent(session_factory, expect_all_attached=True)


def test_legacy_batch_parallel_apply_adopts_once(admin, login, session_factory):
    clients = [admin, login("admin1", create=False), login("admin1", create=False)]
    for rnd in range(max(3, ROUNDS // 3)):
        rate_limit.reset_all()
        s = session_factory()
        s.execute(delete(models.Product))
        s.commit()
        s.close()
        for k in get_store().list_keys():
            get_store().delete(k)
        prods, token = _mk(admin, 2)
        _drop_row(session_factory, token)
        res = _race(clients, lambda c: c.post(f"{B}/{token}/apply", json={}).status_code)
        assert sorted(res) == [200, 409, 409], f"round {rnd}: {res}"
        _assert_consistent(session_factory, expect_all_attached=True)


def test_legacy_batch_assign_and_discard_work(admin, session_factory):
    prods, token = _mk(admin, 2)
    _drop_row(session_factory, token)
    assert admin.put(f"{B}/{token}/items/1", json={"product_id": None}).status_code == 200
    assert admin.delete(f"{B}/{token}").status_code == 200
    assert get_store().list_keys() == [] and get_store().staging_list() == []
    assert _row(session_factory, token).status == "discarded"


# ---------------------------------------------------------------- سلامة المسح
def test_delete_helper_never_removes_a_referenced_file_and_is_repeatable(admin, session_factory):
    prods, token = _mk(admin, 2)
    meta = get_store().staging_read(token)
    k_used, k_free = meta["items"][0]["key"], meta["items"][1]["key"]
    s = session_factory()
    s.execute(update(models.Product).where(models.Product.sku == "S0").values(image_key=k_used))
    s.commit()
    image_batches._delete_unreferenced(s, [k_used, k_free])
    image_batches._delete_unreferenced(s, [k_used, k_free])          # تكرار آمن
    s.close()
    store = get_store()
    assert store.exists(k_used, "main.webp") and not store.exists(k_free, "main.webp")


def test_purge_keeps_files_referenced_by_a_product_and_skips_live_apply(admin, session_factory):
    prods, token = _mk(admin, 2)
    meta = get_store().staging_read(token)
    k_used, k_free = meta["items"][0]["key"], meta["items"][1]["key"]
    s = session_factory()
    s.execute(update(models.Product).where(models.Product.sku == "S0").values(image_key=k_used))
    s.commit()
    s.close()
    path = get_store()._staging(token) / "meta.json"
    old = time.time() - 25 * 3600
    os.utime(path, (old, old))
    rate_limit.reset_all()
    _upload(admin, files={"new.png": _png()})                         # بيعمل purge للدفعات القديمة
    store = get_store()
    assert store.exists(k_used, "main.webp") and not store.exists(k_free, "main.webp")
    assert token not in [t for t, _ in store.staging_list()]
    # دفعة قديمة لكن بتتطبق دلوقتي (lease سارية): الـ purge بيتخطاها
    prods2 = [_prod(admin, "x", sku="X1")]
    t2 = _upload(admin, files={"X1.png": _png((1, 2, 3))}).json()["token"]
    uid = _uid(session_factory)
    s = session_factory()
    image_batches.claim_apply(s, s.get(models.User, uid), t2, False)
    s.close()
    p2 = get_store()._staging(t2) / "meta.json"
    os.utime(p2, (old, old))
    rate_limit.reset_all()
    _upload(admin, files={"n2.png": _png()})
    assert t2 in [t for t, _ in get_store().staging_list()]
    assert get_store().exists(get_store().staging_read(t2)["items"][0]["key"], "main.webp")


def test_row_lifecycle_and_stored_result(admin, session_factory):
    prods, token = _mk(admin, 2)
    row = _row(session_factory, token)
    assert row.status == "pending" and row.generation == 0
    r = admin.post(f"{B}/{token}/apply", json={}).json()
    row = _row(session_factory, token)
    assert row.status == "applied" and row.generation == 1 and row.lease_expires_at is None
    import json
    assert json.loads(row.result_json) == r
