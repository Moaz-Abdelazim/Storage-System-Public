"""
رفع صور المنتجات بالجملة: ZIP (أو صور متعددة) أسماء ملفاتها = SKU أو باركود، مع شاشة مطابقة للي ما اتطابقش.

التدفق:
  1) create_batch: بنفك الـ ZIP (بحدود أمان)، وكل صورة بتتعالج فورًا (تحقق من المحتوى + WebP + Thumbnail) وتتخزن تحت key جديد
     "جاهز" لكن مش مربوط بأي منتج. ملف meta.json (في staging/<token>) بيسجّل كل صورة وحالتها ومنتجها، وصف في جدول image_batches بيسجّل حالة الدفعة.
  2) assign: المستخدم يختار منتج لصورة (أو يشيل الاختيار). المنتج الواحد ليه صورة مطابقة واحدة بس في الدفعة. مسموح بس والدفعة pending.
  3) apply: الصور المطابقة بتتربط بمنتجاتها (commit لكل منتج)، المنتج اللي ليه صورة بيتخطى إلا لو replace_existing. الباقي بيتمسح.
  4) discard / purge_expired: مسح الدفعة وصورها اللي ما اتربطتش (الدفعات القديمة > 24 ساعة بتتمسح تلقائيًا).

الحماية من التزامن (الحالة في الـ DB مش في الملف، فبتشتغل على أكتر من worker/instance):
  - الحالة: pending -> applying -> applied | discarded. أي انتقال هو UPDATE ... WHERE status=... واحد (ذرّي): اللي rowcount بتاعه 1 هو اللي استحوذ.
  - إعادة المحاولة لدفعة applying (طلب تاني) أو applied (اتطبقت) = 409 من غير أي تغيير. (قرار: رفض واضح مش no-op.)
  - الاستحواذ على الدفعة بيحصل **قبل** قراءة meta.json، فمفيش طلب بيشتغل على قراءة قديمة.
  - الـ lease: دفعة applying ومحدّش بيجدّدها (الـ process وقع) تتسترجع بعد APPLY_LEASE_SECONDS. كل استحواذ بيزوّد generation، وكل خطوة بتأثير جانبي
    (ربط منتج / تثبيت applied) بتتحقق من generation داخل نفس الـ transaction. الطلب القديم اللي لسه شغّال بيتوقف (LostOwnership = 409) ومبيكمّلش بالتوازي.
  - مسح الملفات بعد الـ commit وبعد فحص إن مفيش منتج بيشاور عليها (_delete_unreferenced)، ومكرّر بأمان.

الدفعات القديمة (اتعملت قبل migration 0004: meta.json من غير صف في الجدول): بتتحوّل لصف pending أول ما assign/apply/discard/purge تلمسها
(INSERT واحد بينجح والباقي بياخد IntegrityError). مفيش صورة مربوطة بمنتج بتتأثر: الصور المنتظرة مش مربوطة أصلًا، والمربوط محمي بفحص المراجع.

المطابقة: اسم الملف من غير الامتداد == SKU أو الباركود (من غير حساسية لحالة الحروف). لو ما لقيناش وفي آخره رقم ترقيم (_1 أو -2 أو (3))
بنجرب من غيره. اسم بيطابق أكتر من منتج = مبهم (ambiguous) والمستخدم يختار. أكتر من صورة لنفس المنتج: الأولى (أبجديًا) بتتطابق والباقي duplicate.
"""
import io
import json
import logging
import posixpath
import re
import time
import uuid
import zipfile
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

from sqlalchemy import and_, delete, insert, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import models
from ..timezone_utils import now_cairo
from .audit import audit
from .images import MAIN_NAME, MAX_IMAGE_BYTES, THUMB_NAME, ImageError, process_image
from .media_store import get_store

_log = logging.getLogger("app.media")

MAX_BATCH_IMAGES = 300             # عدد الصور في الدفعة الواحدة (المعالجة متزامنة داخل الطلب: سقف يحافظ على زمن الرد)
MAX_ZIP_ENTRIES = 3000
MAX_ZIP_TOTAL_BYTES = 400 * 1024 * 1024
BATCH_TTL_SECONDS = 24 * 3600
APPLY_LEASE_SECONDS = 120          # دفعة applying ومحدّش جدّد الـ lease بتاعها المدة دي (process وقع) تتسترجع. كل منتج بيجدّدها.
ROW_RETENTION_SECONDS = 7 * 24 * 3600   # صفوف applied/discarded بتتحذف بعد المدة دي (قبلها: إعادة المحاولة = 409 مش 404)
_JUNK_NAMES = {".ds_store", "thumbs.db", "desktop.ini"}
_SUFFIX_RE = re.compile(r"(?:[\s_\-]+\d+|\s*\(\d+\))$")

STATUSES = ("matched", "unmatched", "ambiguous", "duplicate", "invalid")


class BatchError(ValueError):
    """مشكلة في الدفعة نفسها (مش في صورة واحدة): رسالة عربي للمستخدم."""


class BatchNotFound(BatchError):
    """الدفعة مش موجودة / انتهت / مش بتاعة المستخدم (404)."""


class BatchConflict(BatchError):
    """الدفعة في حالة مش بتسمح بالعملية دي دلوقتي: بتتطبق من طلب تاني أو اتطبقت قبل كده (409)."""


class LostOwnership(BatchConflict):
    """الطلب ده كان ماسك الدفعة لكن طلب تاني استحوذ عليها بعد انتهاء الـ lease: لازم يتوقف فورًا من غير ما يغيّر حاجة."""


def _not_found() -> BatchNotFound:
    return BatchNotFound("الدفعة مش موجودة أو انتهت (الدفعات بتتمسح بعد 24 ساعة)")


# ------------------------------------------------------------------ تجميع الملفات
def _fix_zip_name(info: zipfile.ZipInfo) -> str:
    name = info.filename
    if not (info.flag_bits & 0x800):  # مش UTF-8: بايثون بيفك cp437، فنجرّب نرجّعها UTF-8 (أسماء عربي من ويندوز/ماك)
        try:
            name = name.encode("cp437").decode("utf-8")
        except (UnicodeEncodeError, UnicodeDecodeError):
            pass
    return name


def _is_junk(path: str) -> bool:
    parts = [p for p in path.replace("\\", "/").split("/") if p]
    base = parts[-1].lower() if parts else ""
    return not parts or "__macosx" in (x.lower() for x in parts) or base in _JUNK_NAMES or base.startswith("._")


def collect_files(uploads: List[Tuple[str, bytes]]) -> List[Tuple[str, Optional[bytes], Optional[str]]]:
    """[(filename, bytes | None, error | None)]. ZIP بيتفك (من غير ما نكتب على disk) وبيتتجاهل ملفات النظام."""
    out: List[Tuple[str, Optional[bytes], Optional[str]]] = []
    for filename, data in uploads:
        if (filename or "").lower().endswith(".zip") or data[:4] == b"PK\x03\x04":
            try:
                zf = zipfile.ZipFile(io.BytesIO(data))
            except zipfile.BadZipFile:
                raise BatchError(f"الملف ({filename}) مش ZIP سليم")
            infos = [i for i in zf.infolist() if not i.is_dir()]
            if len(infos) > MAX_ZIP_ENTRIES or sum(i.file_size for i in infos) > MAX_ZIP_TOTAL_BYTES:
                raise BatchError("ملف الـ ZIP كبير أو غير طبيعي")
            for info in infos:
                name = _fix_zip_name(info)
                if _is_junk(name) or ".." in name.replace("\\", "/").split("/"):
                    continue
                base = posixpath.basename(name.replace("\\", "/"))
                if info.file_size > MAX_IMAGE_BYTES:
                    out.append((base, None, f"الصورة كبيرة جدًا (الحد الأقصى {MAX_IMAGE_BYTES / 1024 / 1024:g} ميجا)"))
                    continue
                with zf.open(info) as f:
                    blob = f.read(MAX_IMAGE_BYTES + 1)  # قراءة محدودة: مبنصدّقش حجم الهيدر
                out.append((base, blob, None) if len(blob) <= MAX_IMAGE_BYTES else (base, None, "الصورة كبيرة جدًا"))
        else:
            if _is_junk(filename or ""):
                continue
            out.append((posixpath.basename((filename or "").replace("\\", "/")), data, None))
    return out


# ------------------------------------------------------------------ المطابقة
def _norm(s: str) -> str:
    return " ".join((s or "").strip().casefold().split())


def _build_maps(db: Session) -> Tuple[Dict[str, List[int]], Dict[str, List[int]]]:
    sku_map: Dict[str, List[int]] = {}
    barcode_map: Dict[str, List[int]] = {}
    for pid, sku, barcode in db.query(models.Product.id, models.Product.sku, models.Product.barcode).all():
        if sku:
            sku_map.setdefault(_norm(sku), []).append(pid)
        if barcode:
            barcode_map.setdefault(_norm(barcode), []).append(pid)
    return sku_map, barcode_map


def match_name(filename: str, sku_map, barcode_map) -> Tuple[str, List[int], Optional[str]]:
    """(status, product_ids, how). status: matched | ambiguous | unmatched."""
    stem = _norm(posixpath.splitext(filename)[0])
    candidates = [stem]
    stripped = _SUFFIX_RE.sub("", stem).strip()
    if stripped and stripped != stem:
        candidates.append(stripped)
    for i, cand in enumerate(candidates):
        ids = sorted(set(sku_map.get(cand, [])) | set(barcode_map.get(cand, [])))
        if len(ids) == 1:
            how = "sku" if cand in sku_map else "barcode"
            return "matched", ids, how + ("_suffix" if i else "")
        if len(ids) > 1:
            return "ambiguous", ids, None
    return "unmatched", [], None


def _dedupe(items: List[dict]) -> None:
    """منتج واحد = صورة مطابقة واحدة: الأولى أبجديًا matched والباقي duplicate."""
    seen: Dict[int, int] = {}
    for it in sorted(items, key=lambda i: i["filename"].lower()):
        if it["status"] == "matched" and it["product_id"] is not None:
            if it["product_id"] in seen:
                it["status"] = "duplicate"
            else:
                seen[it["product_id"]] = it["id"]


# ------------------------------------------------------------------ حالة الدفعة (DB)
def _utcnow() -> datetime:
    """UTC naive: الـ lease بتتقارن بيه (مش توقيت القاهرة: التوقيت الصيفي كان هيزحزح الـ lease ساعة)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _lease_until() -> datetime:
    return _utcnow() + timedelta(seconds=APPLY_LEASE_SECONDS)


def _meta(token: str) -> Optional[dict]:
    try:
        return get_store().staging_read(token)
    except ValueError:
        return None


def _read_row(db: Session, token: str):
    """قراءة طازجة لصف الدفعة. بنقفل الـ transaction الأول: على MySQL (REPEATABLE READ) أي قراءة في transaction مفتوحة ممكن تشوف snapshot قديم."""
    db.rollback()
    return db.execute(
        select(models.ImageBatch.status, models.ImageBatch.user_id, models.ImageBatch.generation, models.ImageBatch.lease_expires_at)
        .where(models.ImageBatch.token == token)
    ).first()


def _ensure_row(db: Session, token: str, user_id: int) -> None:
    """دفعة قديمة (meta.json من غير صف): بتتحوّل لصف pending. لو طلبين عملوها مع بعض واحد بس بينجح والتاني بياخد IntegrityError."""
    if _read_row(db, token) is not None:
        return
    try:
        db.execute(insert(models.ImageBatch).values(
            token=token, user_id=user_id, status="pending", generation=0, replace_existing=False, created_at=now_cairo(), updated_at=now_cairo()))
        db.commit()
    except IntegrityError:
        db.rollback()


def _open(db: Session, token: str, user_id: int) -> dict:
    """meta الدفعة بعد التأكد من الملكية وإن ليها صف (بتتبنّى لو قديمة)."""
    meta = _meta(token)
    if meta is None or meta.get("user_id") != user_id:
        raise _not_found()
    _ensure_row(db, token, user_id)
    return meta


def _raise_for_state(db: Session, token: str):
    """بعد ما انتقال حالة فشل (rowcount = 0): بنقرا الحالة الحالية وبنرفع الخطأ المناسب. مبترجعش."""
    row = _read_row(db, token)
    if row is not None and row.status == "applying":
        raise BatchConflict("الدفعة دي بتتطبق دلوقتي من طلب تاني. استنى لحظات وحدّث الصفحة.")
    if row is not None and row.status == "applied":
        raise BatchConflict("الدفعة دي اتطبقت قبل كده ومفيش حاجة تتعمل تاني.")
    raise _not_found()


def _claimable(now: datetime):
    """الدفعة تتاخد لو pending، أو applying والـ lease خلصت (الـ process اللي كان ماسكها وقع)."""
    return or_(
        models.ImageBatch.status == "pending",
        and_(models.ImageBatch.status == "applying",
             or_(models.ImageBatch.lease_expires_at.is_(None), models.ImageBatch.lease_expires_at < now)),
    )


def claim_apply(db: Session, user: models.User, token: str, replace_existing: bool) -> int:
    """استحواذ ذرّي على الدفعة للتطبيق. بيرجّع الـ generation بتاعنا. 409 لو بتتطبق (lease سارية) أو اتطبقت، 404 لو مش موجودة."""
    uid = user.id
    row = _read_row(db, token)
    if row is None:                                   # دفعة قديمة من غير صف
        meta = _meta(token)
        if meta is None or meta.get("user_id") != uid:
            raise _not_found()
        _ensure_row(db, token, uid)
        row = _read_row(db, token)
    if row is None or row.user_id != uid:
        raise _not_found()
    now = _utcnow()
    res = db.execute(
        update(models.ImageBatch)
        .where(models.ImageBatch.token == token, models.ImageBatch.user_id == uid, _claimable(now))
        .values(status="applying", generation=models.ImageBatch.generation + 1, lease_expires_at=_lease_until(),
                replace_existing=bool(replace_existing), updated_at=now_cairo())
    )
    if res.rowcount != 1:
        db.rollback()
        _raise_for_state(db, token)
    gen = db.execute(select(models.ImageBatch.generation).where(models.ImageBatch.token == token)).scalar_one()
    db.commit()
    return gen


def _delete_unreferenced(db: Session, keys: List[Optional[str]]) -> None:
    """بيمسح ملفات الـ keys اللي مفيش أي منتج بيشاور عليها (بعد الـ commit). مكرّر بأمان: المسح نفسه idempotent والفحص بيتعمل كل مرة."""
    keys = [k for k in dict.fromkeys(keys) if k]
    if not keys:
        return
    db.rollback()
    referenced = {k for (k,) in db.execute(select(models.Product.image_key).where(models.Product.image_key.in_(keys)))}
    db.rollback()
    store = get_store()
    for k in keys:
        if k in referenced:
            continue
        store.delete(k)


# ------------------------------------------------------------------ العمليات
def purge_expired(db: Session) -> int:
    """بيمسح الدفعات القديمة (وصورها اللي مش مربوطة بمنتج). بيتنادى عند إنشاء أي دفعة جديدة. بيتخطى دفعة لسه بتتطبق."""
    store, n, now = get_store(), 0, time.time()
    for token, mtime in store.staging_list():
        if now - mtime <= BATCH_TTL_SECONDS:
            continue
        meta = store.staging_read(token)
        row = _read_row(db, token)
        if row is None and meta is not None:
            _ensure_row(db, token, meta.get("user_id") or 0)
            row = _read_row(db, token)
        if row is not None and row.status in ("pending", "applying"):
            res = db.execute(
                update(models.ImageBatch)
                .where(models.ImageBatch.token == token, _claimable(_utcnow()))
                .values(status="discarded", lease_expires_at=None, updated_at=now_cairo())
            )
            if res.rowcount != 1:                    # لسه بتتطبق (lease سارية): نسيبها
                db.rollback()
                continue
            db.commit()
        _delete_unreferenced(db, [it.get("key") for it in (meta or {}).get("items", [])])
        store.staging_delete(token)
        n += 1
    db.execute(delete(models.ImageBatch).where(
        models.ImageBatch.status.in_(("applied", "discarded")),
        models.ImageBatch.updated_at < now_cairo() - timedelta(seconds=ROW_RETENTION_SECONDS)))
    db.commit()
    return n


def create_batch(db: Session, user: models.User, uploads: List[Tuple[str, bytes]]) -> dict:
    files = collect_files(uploads)
    if not files:
        raise BatchError("مفيش صور في الملفات اللي اترفعت")
    if len(files) > MAX_BATCH_IMAGES:
        raise BatchError(f"عدد الصور كبير ({len(files)}). الحد الأقصى {MAX_BATCH_IMAGES} صورة في المرة الواحدة، قسّمها على دفعات")
    uid = user.id
    purge_expired(db)
    store = get_store()
    sku_map, barcode_map = _build_maps(db)
    token = uuid.uuid4().hex
    items: List[dict] = []
    try:
        for n, (name, blob, err) in enumerate(sorted(files, key=lambda f: f[0].lower()), start=1):
            item = {"id": n, "filename": name, "key": None, "status": "invalid", "error": err, "product_id": None, "candidates": [], "how": None}
            if err is None:
                try:
                    processed = process_image(blob)
                    key = uuid.uuid4().hex
                    try:
                        store.put(key, MAIN_NAME, processed.main)
                        store.put(key, THUMB_NAME, processed.thumb)
                    except Exception:
                        store.delete(key)
                        raise
                    item["key"] = key
                    status, ids, how = match_name(name, sku_map, barcode_map)
                    item.update(status=status, how=how, product_id=ids[0] if status == "matched" else None,
                                candidates=ids if status == "ambiguous" else [])
                except ImageError as exc:
                    item["error"] = str(exc)
                except Exception:
                    _log.exception("image batch: storing %s failed", name)
                    item["error"] = "تعذّر حفظ الصورة"
            items.append(item)
        _dedupe(items)
        meta = {"token": token, "user_id": uid, "created": time.time(), "items": items}
        store.staging_write(token, meta)
        db.execute(insert(models.ImageBatch).values(
            token=token, user_id=uid, status="pending", generation=0, replace_existing=False, created_at=now_cairo(), updated_at=now_cairo()))
        db.commit()
    except Exception:
        db.rollback()
        for it in items:
            if it.get("key"):
                store.delete(it["key"])
        store.staging_delete(token)
        raise
    return meta


def load_batch(token: str, user: models.User) -> dict:
    """قراءة فقط (GET / thumbnails): من الملف، من غير DB."""
    meta = _meta(token)
    if meta is None or meta.get("user_id") != user.id:
        raise _not_found()
    return meta


def _save(meta: dict) -> None:
    get_store().staging_write(meta["token"], meta)


def serialize(db: Session, meta: dict) -> dict:
    items = meta["items"]
    ids = {i for it in items for i in ([it["product_id"]] if it["product_id"] else []) + it.get("candidates", [])}
    prods = {}
    if ids:
        for pid, name, sku, barcode, image_key in db.query(models.Product.id, models.Product.name, models.Product.sku, models.Product.barcode, models.Product.image_key).filter(models.Product.id.in_(ids)).all():
            prods[pid] = {"id": pid, "name": name, "sku": sku, "barcode": barcode, "has_image": bool(image_key)}
    token = meta["token"]
    out = []
    for it in items:
        out.append({
            "id": it["id"], "filename": it["filename"], "status": it["status"], "error": it["error"], "how": it["how"],
            "product": prods.get(it["product_id"]) if it["product_id"] else None,
            "candidates": [prods[c] for c in it.get("candidates", []) if c in prods],
            "thumb_url": f"/api/product-images/batches/{token}/items/{it['id']}/thumb" if it["key"] else None,
        })
    counts = {s: sum(1 for it in items if it["status"] == s) for s in STATUSES}
    return {"token": token, "total": len(items), "counts": counts, "items": out}


def assign(db: Session, user: models.User, token: str, item_id: int, product_id: Optional[int]) -> dict:
    """بيغيّر مطابقة صورة. مسموح بس والدفعة pending: بنمسك صف الدفعة (UPDATE) طول قراءة/كتابة meta فمفيش apply يستحوذ في النص ولا assign يضيّع تعديل assign تاني."""
    uid = user.id
    _open(db, token, uid)
    res = db.execute(update(models.ImageBatch)
                     .where(models.ImageBatch.token == token, models.ImageBatch.user_id == uid, models.ImageBatch.status == "pending")
                     .values(updated_at=now_cairo()))
    if res.rowcount != 1:
        db.rollback()
        _raise_for_state(db, token)
    try:
        meta = _meta(token)                          # بنقرا بعد القفل: مفيش تعديل ضايع
        if meta is None:
            raise _not_found()
        item = next((i for i in meta["items"] if i["id"] == item_id), None)
        if item is None:
            raise BatchError("الصورة مش موجودة في الدفعة")
        if item["key"] is None:
            raise BatchError("الصورة دي فيها مشكلة ومينفعش تتربط")
        if product_id is None:
            item.update(status="unmatched", product_id=None, how=None)
        else:
            if db.query(models.Product.id).filter(models.Product.id == product_id).first() is None:
                raise BatchError("المنتج مش موجود")
            for other in meta["items"]:  # المنتج الواحد = صورة واحدة: اللي كانت متطابقة معاه قبل كده بتبقى duplicate
                if other is not item and other["product_id"] == product_id and other["status"] == "matched":
                    other["status"] = "duplicate"
            item.update(status="matched", product_id=product_id, how="manual", candidates=[])
        _save(meta)
        db.commit()
    except BaseException:
        db.rollback()
        raise
    return meta


def _apply_item(db: Session, user: models.User, token: str, gen: int, it: dict, replace_existing: bool) -> Tuple[str, Optional[str]]:
    """منتج واحد في transaction واحدة. بيرجّع ("applied" | "skipped" | "failed", رسالة).
    أول خطوة: تجديد الـ lease + التحقق إننا لسه صاحبين الدفعة (نفس الـ transaction بتاعة ربط المنتج: لو غيرنا استحوذ، الطلب ده بيتوقف قبل أي تغيير)."""
    res = db.execute(update(models.ImageBatch)
                     .where(models.ImageBatch.token == token, models.ImageBatch.status == "applying", models.ImageBatch.generation == gen)
                     .values(lease_expires_at=_lease_until(), updated_at=now_cairo()))
    if res.rowcount != 1:
        db.rollback()
        raise LostOwnership("الدفعة اتاخدت من طلب تاني، الطلب ده اتوقف من غير تغيير. حدّث الصفحة.")
    product = db.get(models.Product, it["product_id"], populate_existing=True)
    if product is None:
        db.commit()
        return "failed", "المنتج اتحذف"
    if product.image_key == it["key"]:               # اتربطت قبل كده (استرجاع بعد crash) أو نفس الـ key: مفيش حاجة تتغيّر ومفيش مسح
        db.commit()
        return "applied", None
    if product.image_key and not replace_existing:
        db.commit()
        return "skipped", None
    old = product.image_key
    product.image_key = it["key"]
    audit(db, user, "product", product.id, "image_set", {"source": "batch", "replaced": bool(old)})
    try:
        db.commit()
    except Exception:
        db.rollback()
        _log.exception("image batch: apply %s failed", it["filename"])
        return "failed", "تعذّر حفظ الصورة"
    if old:
        _delete_unreferenced(db, [old])              # بعد الـ commit وبعد فحص المراجع
    return "applied", None


def _finalize(db: Session, token: str, gen: int, result: dict) -> None:
    """تثبيت applied (بشرط generation بتاعنا). بعدها محدّش يقدر يستحوذ على الدفعة تاني."""
    res = db.execute(update(models.ImageBatch)
                     .where(models.ImageBatch.token == token, models.ImageBatch.status == "applying", models.ImageBatch.generation == gen)
                     .values(status="applied", lease_expires_at=None, result_json=json.dumps(result, ensure_ascii=False), updated_at=now_cairo()))
    if res.rowcount != 1:
        db.rollback()
        raise LostOwnership("الدفعة اتاخدت من طلب تاني، الطلب ده اتوقف من غير تغيير. حدّث الصفحة.")
    db.commit()


def apply_batch(db: Session, user: models.User, token: str, replace_existing: bool) -> dict:
    """بيربط الصور المطابقة بمنتجاتها وبينهي الدفعة (الصور غير المطابقة بتتمسح). 409 لو بتتطبق أو اتطبقت."""
    gen = claim_apply(db, user, token, replace_existing)
    meta = _meta(token)                              # بعد الاستحواذ: القراءة دي مش قديمة (assign مرفوض والدفعة applying)
    if meta is None:                                 # صف من غير ملفات (مش متوقع): نقفله ونرجّع 404
        db.execute(update(models.ImageBatch)
                   .where(models.ImageBatch.token == token, models.ImageBatch.generation == gen)
                   .values(status="discarded", lease_expires_at=None, updated_at=now_cairo()))
        db.commit()
        raise _not_found()
    applied = skipped = 0
    failed: List[dict] = []
    attached: set = set()
    for it in meta["items"]:
        if it["status"] != "matched" or not it["key"] or not it["product_id"]:
            continue
        state, msg = _apply_item(db, user, token, gen, it, replace_existing)
        if state == "applied":
            applied += 1
            attached.add(it["key"])
        elif state == "skipped":
            skipped += 1
        else:
            failed.append({"filename": it["filename"], "message": msg})
    left = sum(1 for it in meta["items"] if it["status"] in ("unmatched", "ambiguous", "duplicate"))
    invalid = sum(1 for it in meta["items"] if it["status"] == "invalid")
    result = {"applied": applied, "skipped_existing": skipped, "failed": failed, "unmatched_discarded": left, "invalid": invalid}
    _finalize(db, token, gen, result)                # بعد كده الدفعة applied ومحدّش يقدر يستحوذ عليها
    _delete_unreferenced(db, [it["key"] for it in meta["items"] if it["key"] and it["key"] not in attached])   # كل صورة ما اتربطتش تتمسح
    get_store().staging_delete(token)
    return result


def discard(db: Session, user: models.User, token: str) -> None:
    """مسح الدفعة. 409 لو بتتطبق دلوقتي (lease سارية). دفعة applying وقعت (lease خلصت) ممكن تتمسح: اللي اتربط بمنتج بيفضل (فحص المراجع)."""
    uid = user.id
    meta = _open(db, token, uid)
    res = db.execute(update(models.ImageBatch)
                     .where(models.ImageBatch.token == token, models.ImageBatch.user_id == uid, _claimable(_utcnow()))
                     .values(status="discarded", lease_expires_at=None, updated_at=now_cairo()))
    if res.rowcount != 1:
        db.rollback()
        _raise_for_state(db, token)
    db.commit()
    _delete_unreferenced(db, [it["key"] for it in meta["items"] if it["key"]])
    get_store().staging_delete(token)
