"""
الجرد الدوري. الدورة: draft (إنشاء + لقطة بالأرصدة) ← counting (إدخال/استيراد الكميات المعدودة) ← review (مراجعة الفروقات)
← approved (التسوية الفعلية). أو cancelled. التسوية بتحصل وقت الاعتماد بس.

الجرد مع استمرار الحركة (migration 0005 + سجل حركات المخزون stock_movements):
- لقطة النظام (system_qty) بتتاخد وقت الإنشاء مع seq بتاع كل (منتج + مكان) في نفس الـ statement (snapshot_seq).
- كل سطر بيتسجّل له **وقت العد الفعلي** (cutoff_seq): آخر حركة اتحسبت قبل العد. الوقت إما لحظة الحفظ (الدقيق: seq بيتقرا وقتها)،
  أو وقت معلن من المستخدم (declared_count_at: Excel أو إدخال متأخر) وبيتحوّل لـ seq من وقت الحركات.
- المتوقع وقت العد (expected_qty) = لقطة الجرد + الحركات لحد الـ cutoff (حركات قبل العد بتحدّث الكمية الأصلية المتوقعة).
- فرق الجرد = المعدود - المتوقع وقت العد. وقت الاعتماد بنطبّق الفرق ده على **الرصيد الحالي** للمكان: حركات بعد العد (بيع، وارد،
  نقل، إلغاء) بتفضل محفوظة والرصيد النهائي المتوقع = الرصيد الحالي + الفرق.
- الصفحة بتعرض ملخصًا بدل تفاصيل كل حركة: الوارد/الصادر قبل العد وبعده، الكمية الأصلية، المعدودة، والرصيد النهائي المتوقع.
- تعديل عدد موجود لازم يحدّد نوعه: correction (تصحيح كتابة: العدد بس، وقت العد والمتوقع زي ما هم) أو recount (إعادة عد فعلية: وقت جديد).
- سطر مشكوك فيه مبيتعتمدش وبيفضل معلّق للمراجعة (state=review + reason): وقت العد مجهول (استيراد Excel من غير وقت)، سطر من جلسة قديمة
  (من قبل migration 0005) محتاج إعادة عد، حركة في ±10 دقايق من وقت العد المعلن، أو تسوية هتخلّي الرصيد سالب أو أقل من المحجوز.
- الاعتماد جزئي: السطور السليمة بتتسوّى (approved_at) وبتتقفل، والمشكوك فيها بتفضل معلّقة والجلسة بتفضل review. لو مفيش سطر سليم
  والباقي معلّق = 409 (ومفيش حاجة بتتغيّر). لما مفيش سطور معلّقة الجلسة بتتحوّل approved.
- الاعتماد ذرّي: بنمسك صف الجلسة بـ UPDATE ... WHERE status='review' (rowcount=1 وإلا 409) فمفيش اعتماد متزامن، وكل شيء في
  transaction واحدة. كل سطر فيه فرق بيعمل QuantityAdjustment مستقل + سجل تدقيق. القيم المالية بتظهر بـ finance.view بس.
"""
import io
from collections import defaultdict
from datetime import datetime, timedelta
from decimal import Decimal
from typing import List, Literal, Optional

import pandas as pd
from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import and_, case, func, insert, select, update
from sqlalchemy.orm import Session

from .. import auth, models, permissions
from ..database import get_db
from ..location_utils import LocationIndex, lock_products
from ..money import q3
from ..query_helpers import contains, page_args, paged
from ..services import inventory
from ..services.audit import audit
from ..timezone_utils import CAIRO_TZ, now_cairo
from . import excel_io

router = APIRouter(prefix="/api/stocktakes", tags=["Stocktake"])

MAX_LINES = 50_000
MAX_COUNTS_PER_CALL = 1000
EDITABLE = ("draft", "counting")
STATUS_LABEL = {"draft": "مسودة", "counting": "جاري العدّ", "review": "مراجعة", "approved": "معتمد", "cancelled": "ملغي"}
S, SL = models.Stocktake, models.StocktakeLine
M, C, PL = models.StockMovement, models.StockCursor, models.ProductLocation
NO_LIMIT = 2_147_483_647
COUNT_TIME_SLACK = timedelta(minutes=10)  # حركة في ±المدة دي من وقت العد المعلن = وقت العد مشكوك فيه: السطر يتعلّق ويطلب إعادة عد
REASON_TEXT = {
    "no_count_time": "وقت العد غير محدد (استيراد من Excel من غير وقت): حدّد وقت العد أو أعد العد",
    "legacy_snapshot": "سطر من جلسة اتفتحت قبل التحديث: أعد العد",
    "movement_near_count_time": "في حركة قريبة (±10 دقايق) من وقت العد المعلن: أعد العد",
    "negative_result": "التسوية هتخلّي الرصيد سالب",
    "below_reserved": "التسوية هتنزّل الرصيد تحت المحجوز",
}


class StocktakeCreate(BaseModel):
    warehouse_id: Optional[int] = None
    location_id: Optional[int] = None
    note: Optional[str] = Field(default=None, max_length=500)


class CancelIn(BaseModel):
    reason: Optional[str] = Field(default=None, max_length=300)


class CountIn(BaseModel):
    line_id: int
    counted_qty: Optional[float] = Field(default=None, ge=0, le=1e9)
    kind: Optional[Literal["correction", "recount"]] = None  # لازم لو السطر معدود بالفعل: تصحيح كتابة أو إعادة عد فعلية
    declared_count_at: Optional[datetime] = None  # وقت العد الفعلي لو مختلف عن لحظة الحفظ (توقيت القاهرة لو من غير منطقة زمنية)


class CountsIn(BaseModel):
    counts: List[CountIn] = Field(max_length=MAX_COUNTS_PER_CALL)


class LineIn(BaseModel):
    product_id: int
    location_id: int
    counted_qty: float = Field(ge=0, le=1e9)


def _get(db: Session, stocktake_id: int) -> models.Stocktake:
    st = db.get(S, stocktake_id)
    if not st:
        raise HTTPException(status_code=404, detail="جلسة الجرد مش موجودة")
    return st


def _transition(db: Session, st: models.Stocktake, allowed: tuple, new: str, **extra) -> None:
    """انتقال حالة ذرّي: UPDATE ... WHERE status IN (allowed). rowcount != 1 يعني حد غيّرها قبلنا (409)."""
    res = db.execute(
        update(S).where(S.id == st.id, S.status.in_(allowed)).values(status=new, **extra),
        execution_options={"synchronize_session": False},
    )
    if res.rowcount != 1:
        db.rollback()
        current = db.query(S.status).filter(S.id == st.id).scalar()
        if current == new:  # نفس الخطوة اتنفّذت قبل كده (إعادة إرسال / ضغطتين) - مفيش أثر تاني
            raise HTTPException(status_code=409, detail=f"الجرد ده بالفعل ({STATUS_LABEL.get(new, new)}) - مفيش حاجة اتطبقت تاني")
        raise HTTPException(status_code=409, detail="حالة الجرد اتغيّرت - حدّث الصفحة وجرّب تاني")
    db.refresh(st)


def _baseline(db: Session, product_id: int, location_id: int):
    """(الرصيد، seq) لمكان في statement واحد: الرصيد والعدّاد من نفس الـ snapshot (بيتغيّروا في نفس الـ transaction)، فمفيش حركة بتتحسب مرتين."""
    qty_sq = select(PL.quantity).where(PL.product_id == product_id, PL.location_id == location_id).scalar_subquery()
    seq_sq = select(C.seq).where(C.product_id == product_id, C.location_id == location_id).scalar_subquery()
    qty, seq = db.execute(select(func.coalesce(qty_sq, 0), func.coalesce(seq_sq, 0))).one()
    return float(qty), int(seq)


def _declared(st: models.Stocktake, dt: datetime) -> datetime:
    """وقت العد المعلن: لازم يكون بعد فتح الجلسة ومش في المستقبل. من غير منطقة زمنية = توقيت القاهرة."""
    if dt.tzinfo is not None:
        dt = dt.astimezone(CAIRO_TZ).replace(tzinfo=None)
    if st.created_at and dt < st.created_at:
        raise HTTPException(status_code=400, detail="وقت العد لازم يكون بعد فتح جلسة الجرد")
    if dt > now_cairo() + timedelta(minutes=1):
        raise HTTPException(status_code=400, detail="وقت العد مينفعش يكون في المستقبل")
    return dt


def _ledger_expected(db: Session, lines: List[models.StocktakeLine], declared_at: Optional[datetime]) -> dict:
    """لكل سطر (ليه snapshot_seq): (cutoff_seq، المتوقع وقت العد) = لقطة الجرد + مجموع الحركات بعد اللقطة لحد الـ cutoff.
    من غير وقت معلن: كل الحركات المسجّلة لحد دلوقتي. بوقت معلن: الحركات اللي created_at بتاعها <= الوقت ده بس. statement واحد = قراءة متسقة."""
    out, by_id = {}, {l.id: l for l in lines}
    ids = list(by_id)
    for k in range(0, len(ids), 500):
        conds = [M.product_id == SL.product_id, M.location_id == SL.location_id, M.seq > SL.snapshot_seq]
        if declared_at is not None:
            conds.append(M.created_at <= declared_at)
        rows = db.execute(
            select(SL.id, func.coalesce(func.max(M.seq), SL.snapshot_seq), func.coalesce(func.sum(M.delta), 0))
            .select_from(SL).outerjoin(M, and_(*conds)).where(SL.id.in_(ids[k:k + 500])).group_by(SL.id, SL.snapshot_seq)
        ).all()
        for lid, cut, total in rows:
            out[lid] = (int(cut), float(q3(by_id[lid].system_qty + float(total))))
    return out


def _stamp(db: Session, lines: List[models.StocktakeLine], declared_at: Optional[datetime], now: datetime) -> None:
    """بيسجّل وقت العد والـ cutoff والمتوقع لسطور اتعدّت. السطر القديم (من غير snapshot_seq) بيتأسس من جديد على رصيد اللحظة دي."""
    fresh = [l for l in lines if l.snapshot_seq is not None]
    for l in lines:
        if l.snapshot_seq is None:
            qty, seq = _baseline(db, l.product_id, l.location_id)
            l.system_qty, l.snapshot_seq = qty, seq
            l.cutoff_seq, l.expected_qty = seq, float(q3(qty))
            l.counted_at, l.declared_count_at, l.count_source = now, None, "app"
    if fresh:
        res = _ledger_expected(db, fresh, declared_at)
        for l in fresh:
            l.cutoff_seq, l.expected_qty = res[l.id]
            l.counted_at, l.declared_count_at = now, declared_at
            l.count_source = "declared" if declared_at else "app"


def _mark_no_time(l: models.StocktakeLine, now: datetime) -> None:
    """عدد من غير وقت عد (استيراد Excel): بيتحفظ لكن مفيش cutoff ولا متوقع: السطر معلّق لحد ما الوقت يتحدد أو يتعاد العد."""
    l.counted_at, l.declared_count_at, l.count_source, l.cutoff_seq, l.expected_qty = now, None, "excel", None, None


def _clear_count(l: models.StocktakeLine) -> None:
    l.counted_qty = l.counted_at = l.declared_count_at = l.count_source = l.cutoff_seq = l.expected_qty = None


def _movement_aggregates(db: Session, ids: List[int]) -> dict:
    """وارد/صادر قبل العد وبعده لكل سطر (statement واحد). سطر من غير cutoff: كل الحركات بعد اللقطة بتتحسب "قبل" (= منذ فتح الجلسة)."""
    if not ids:
        return {}
    cut = func.coalesce(SL.cutoff_seq, NO_LIMIT)

    def total(cond):
        return func.coalesce(func.sum(case((cond, M.delta), else_=0)), 0)

    rows = db.execute(
        select(SL.id, total(and_(M.seq <= cut, M.delta > 0)), total(and_(M.seq <= cut, M.delta < 0)),
               total(and_(M.seq > cut, M.delta > 0)), total(and_(M.seq > cut, M.delta < 0)))
        .select_from(SL)
        .outerjoin(M, and_(M.product_id == SL.product_id, M.location_id == SL.location_id, M.seq > func.coalesce(SL.snapshot_seq, NO_LIMIT)))
        .where(SL.id.in_(ids)).group_by(SL.id)
    ).all()
    return {r[0]: (round(abs(float(r[1])), 3), round(abs(float(r[2])), 3), round(abs(float(r[3])), 3), round(abs(float(r[4])), 3)) for r in rows}


def _balances(db: Session, lines: List[models.StocktakeLine]) -> dict:
    """الرصيد الحالي والمحجوز لكل (منتج، مكان) للعرض (من غير قفل)."""
    pids = sorted({l.product_id for l in lines})
    out = {}
    for k in range(0, len(pids), 500):
        for pid, lid, qty, reserved in db.query(PL.product_id, PL.location_id, PL.quantity, PL.reserved).filter(PL.product_id.in_(pids[k:k + 500])).all():
            out[(pid, lid)] = (q3(qty), q3(reserved))
    return out


def _near_count_time(db: Session, lines: List[models.StocktakeLine]) -> set:
    """أسطر وقت العد المعلن بتاعها فيه حركة جنبه (±COUNT_TIME_SLACK): الوقت مش كفاية يحدد هل الحركة قبل العد ولا بعده."""
    declared = [l for l in lines if l.declared_count_at is not None and l.snapshot_seq is not None and l.approved_at is None]
    if not declared:
        return set()
    lo = min(l.declared_count_at for l in declared) - COUNT_TIME_SLACK
    hi = max(l.declared_count_at for l in declared) + COUNT_TIME_SLACK
    by_key = defaultdict(list)
    for l in declared:
        by_key[(l.product_id, l.location_id)].append(l)
    pids, near = sorted({l.product_id for l in declared}), set()
    for k in range(0, len(pids), 500):
        for pid, lid, seq, at in db.execute(select(M.product_id, M.location_id, M.seq, M.created_at).where(
                M.product_id.in_(pids[k:k + 500]), M.created_at >= lo, M.created_at <= hi)).all():
            for l in by_key.get((pid, lid), ()):
                if seq > l.snapshot_seq and abs(at - l.declared_count_at) <= COUNT_TIME_SLACK:
                    near.add(l.id)
    return near


def _classify(l: models.StocktakeLine, cur: Decimal, reserved: Decimal, near: bool):
    """(الحالة، السبب، الفرق، الرصيد النهائي المتوقع). الفرق = المعدود - المتوقع وقت العد. النهائي = الرصيد الحالي + الفرق."""
    if l.approved_at is not None:
        diff = None if l.expected_qty is None else q3(l.counted_qty) - q3(l.expected_qty)
        return "settled", None, diff, (None if l.final_qty is None else q3(l.final_qty))
    if l.counted_qty is None:
        return "uncounted", None, None, None
    if l.snapshot_seq is None:
        return "review", "legacy_snapshot", None, None
    if l.cutoff_seq is None or l.expected_qty is None:
        return "review", "no_count_time", None, None
    diff = q3(l.counted_qty) - q3(l.expected_qty)
    target = cur + diff
    if near:
        return "review", "movement_near_count_time", diff, target
    if target < 0:
        return "review", "negative_result", diff, target
    if target < reserved:
        return "review", "below_reserved", diff, target
    return "ready", None, diff, target


def _problem_text(name, code, reason, cur, diff, target, reserved) -> str:
    if reason == "negative_result":
        return f"({name}) في {code}: الرصيد الحالي {float(cur):g} والفرق {float(diff):+g} هيخلّيه سالب"
    if reason == "below_reserved":
        return f"({name}) في {code}: الرصيد الجديد {float(target):g} أقل من المحجوز {float(reserved):g}"
    return f"({name}) في {code}: {REASON_TEXT.get(reason, reason)}"


def _note(unit: Optional[str], timed: bool, in_b: float, out_b: float, in_a: float, out_a: float) -> Optional[str]:
    """ملخص الحركات (مش تفاصيل كل حركة): «الوارد قبل العد: 5 قطع، الصادر بعد العد: 3 قطع»."""
    u = unit or "قطع"
    parts = []
    if timed:
        for label, v in (("الوارد قبل العد", in_b), ("الصادر قبل العد", out_b), ("الوارد بعد العد", in_a), ("الصادر بعد العد", out_a)):
            if v:
                parts.append(f"{label}: {v:g} {u}")
    else:
        for label, v in (("الوارد منذ فتح الجلسة", in_b), ("الصادر منذ فتح الجلسة", out_b)):
            if v:
                parts.append(f"{label}: {v:g} {u}")
    return "، ".join(parts) or None


def _summary(db: Session, st_id: int, show_value: bool) -> dict:
    base = (SL.stocktake_id == st_id,)
    exp = case((SL.snapshot_seq.is_(None), SL.system_qty), else_=SL.expected_qty)  # سطر قديم: المقارنة باللقطة (للعرض بس)
    diff = SL.counted_qty - exp  # NULL لو المتوقع مجهول (وقت العد مش محدد): بيتتجاهل في المجاميع
    counted_ok = SL.counted_qty.isnot(None)
    known = (counted_ok, exp.isnot(None))
    total = db.query(func.count(SL.id)).filter(*base).scalar() or 0
    counted = db.query(func.count(SL.id)).filter(*base, counted_ok).scalar() or 0
    diff_lines = db.query(func.count(SL.id)).filter(*base, *known, SL.counted_qty != exp).scalar() or 0
    net, net_value = db.query(
        func.coalesce(func.sum(diff), 0), func.coalesce(func.sum(diff * func.coalesce(SL.unit_price, 0)), 0)
    ).filter(*base, *known).first()
    surplus = db.query(func.coalesce(func.sum(diff), 0)).filter(*base, *known, diff > 0).scalar() or 0
    shortage = db.query(func.coalesce(func.sum(-diff), 0)).filter(*base, *known, diff < 0).scalar() or 0
    settled = db.query(func.count(SL.id)).filter(*base, SL.approved_at.isnot(None)).scalar() or 0
    needs_time = db.query(func.count(SL.id)).filter(*base, counted_ok, SL.approved_at.is_(None), (SL.snapshot_seq.is_(None)) | (SL.cutoff_seq.is_(None))).scalar() or 0
    return {
        "lines_total": int(total), "counted": int(counted), "uncounted": int(total) - int(counted), "diff_lines": int(diff_lines),
        "surplus_qty": round(float(surplus), 3), "shortage_qty": round(float(shortage), 3), "net_qty": round(float(net or 0), 3),
        "net_value": round(float(net_value or 0), 2) if show_value else None,  # بأسعار البيع وقت إنشاء الجرد
        "settled": int(settled), "needs_count_time": int(needs_time),
    }


def _header(st: models.Stocktake, idx: LocationIndex) -> dict:
    scope = None
    if st.location_id and st.location_id in idx.locations:
        scope = idx.full_code(st.location_id)
    elif st.warehouse_id and st.warehouse_id in idx.warehouses:
        scope = idx.warehouses[st.warehouse_id].code
    return {
        "id": st.id, "status": st.status, "status_label": STATUS_LABEL.get(st.status, st.status), "note": st.note,
        "warehouse_id": st.warehouse_id, "location_id": st.location_id, "scope": scope,
        "created_by": st.created_by_username, "created_at": st.created_at,
        "approved_by": st.approved_by_username, "approved_at": st.approved_at,
        "cancel_reason": st.cancel_reason, "cancelled_by": st.cancelled_by_username, "cancelled_at": st.cancelled_at,
    }


@router.post("", status_code=201)
def create_stocktake(
    payload: StocktakeCreate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(auth.require_permission("stocktake.manage")),
):
    """إنشاء جلسة جرد لمخزن أو موقع (بكل اللي تحته) + لقطة بأرصدة كل المنتجات الموجودة فيه (الأرصدة > 0)."""
    if bool(payload.warehouse_id) == bool(payload.location_id):
        raise HTTPException(status_code=400, detail="حدد مخزن أو موقع (واحد بس منهم)")
    idx = LocationIndex(db)
    if payload.warehouse_id and payload.warehouse_id not in idx.warehouses:
        raise HTTPException(status_code=404, detail="المخزن مش موجود")
    if payload.location_id and payload.location_id not in idx.locations:
        raise HTTPException(status_code=404, detail="الموقع مش موجود")
    scope = idx.scope_ids(payload.warehouse_id, payload.location_id)
    P = models.Product
    seq_sq = select(C.seq).where(C.product_id == PL.product_id, C.location_id == PL.location_id).scalar_subquery()
    rows = (
        db.query(PL.product_id, PL.location_id, PL.quantity, P.price, P.name, func.coalesce(seq_sq, 0))  # الرصيد والـ seq في statement واحد
        .join(P, P.id == PL.product_id)
        .filter(PL.location_id.in_(scope), PL.quantity > 0)
        .all()
    )
    if len(rows) > MAX_LINES:
        raise HTTPException(status_code=400, detail=f"الجرد فيه أسطر كتير ({len(rows)}) - اختار موقع أصغر (الحد {MAX_LINES})")
    rows.sort(key=lambda r: (idx.full_code(r[1]), r[4] or "", r[0]))
    st = S(warehouse_id=payload.warehouse_id, location_id=payload.location_id, status="draft",
           note=(payload.note or "").strip() or None, created_by_id=current_user.id, created_by_username=current_user.username)
    db.add(st)
    db.flush()
    if rows:
        db.execute(insert(SL), [
            {"stocktake_id": st.id, "product_id": r[0], "location_id": r[1], "system_qty": r[2], "counted_qty": None, "unit_price": r[3], "snapshot_seq": int(r[5])}
            for r in rows
        ])
    audit(db, current_user, "stocktake", st.id, "create", {"scope": _header(st, idx)["scope"], "lines": len(rows)})
    db.commit()
    db.refresh(st)
    return {**_header(st, idx), "lines_total": len(rows)}


@router.get("")
def list_stocktakes(
    status: Optional[str] = None, page: int = 1, page_size: int = 15,
    db: Session = Depends(get_db), current_user: models.User = Depends(auth.require_permission("stocktake.manage")),
):
    idx = LocationIndex(db)
    q = db.query(S)
    if status in STATUS_LABEL:
        q = q.filter(S.status == status)
    pg, size = page_args(page, page_size, default=15)
    total = q.count()
    rows = q.order_by(S.id.desc()).offset((pg - 1) * size).limit(size).all()
    ids = [r.id for r in rows]
    counts = {}
    if ids:
        for sid, n, c in db.query(SL.stocktake_id, func.count(SL.id), func.count(SL.counted_qty)).filter(SL.stocktake_id.in_(ids)).group_by(SL.stocktake_id).all():
            counts[sid] = (n, c)
    items = [{**_header(r, idx), "lines_total": counts.get(r.id, (0, 0))[0], "counted": counts.get(r.id, (0, 0))[1]} for r in rows]
    return paged(items, total, pg, size)


@router.get("/{stocktake_id}")
def get_stocktake(
    stocktake_id: int, page: int = 1, page_size: int = 50, search: Optional[str] = None,
    only_diff: int = 0, only_uncounted: int = 0,
    db: Session = Depends(get_db), current_user: models.User = Depends(auth.require_permission("stocktake.manage")),
):
    st = _get(db, stocktake_id)
    idx = LocationIndex(db)
    show_value = permissions.has_permission(current_user, "finance.view")
    P = models.Product
    q = db.query(SL, P).join(P, P.id == SL.product_id).filter(SL.stocktake_id == st.id)
    if search and search.strip():
        q = q.filter(contains(P.name, search) | contains(P.sku, search) | contains(P.barcode, search))
    if only_diff:
        q = q.filter(SL.counted_qty.isnot(None), (SL.expected_qty.is_(None)) | (SL.counted_qty != SL.expected_qty))
    if only_uncounted:
        q = q.filter(SL.counted_qty.is_(None))
    pg, size = page_args(page, page_size, default=50, max_value=200)
    total = q.count()
    rows = q.order_by(SL.id).offset((pg - 1) * size).limit(size).all()
    lines = [l for l, _ in rows]
    agg = _movement_aggregates(db, [l.id for l in lines])
    bal = _balances(db, lines)
    near = _near_count_time(db, lines) if st.status in ("counting", "review", "draft") else set()
    items = []
    for line, p in rows:
        cur, reserved = bal.get((line.product_id, line.location_id), (Decimal(0), Decimal(0)))
        in_b, out_b, in_a, out_a = agg.get(line.id, (0.0, 0.0, 0.0, 0.0))
        timed = line.counted_qty is not None and line.cutoff_seq is not None
        if st.status in ("approved", "cancelled"):   # جلسة مقفولة: من غير تصنيف "مشكوك فيه" (ممكن تكون قديمة قبل migration 0005)
            exp = line.expected_qty if line.expected_qty is not None else line.system_qty
            diff = None if line.counted_qty is None else q3(line.counted_qty) - q3(exp)
            state = "uncounted" if line.counted_qty is None else ("settled" if st.status == "approved" else "closed")
            reason, final = None, (None if line.final_qty is None else q3(line.final_qty))
        else:
            state, reason, diff, final = _classify(line, cur, reserved, line.id in near)
        if line.counted_qty is None and line.snapshot_seq is not None:
            expected = float(q3(line.system_qty + in_b - out_b))          # لسه ماتعدّش: المتوقع دلوقتي (تقريبي لحد ما العد يتسجل)
        else:
            expected = None if line.expected_qty is None else float(q3(line.expected_qty))
        fdiff = None if diff is None else float(diff)
        items.append({
            "line_id": line.id, "product_id": p.id, "product_name": p.name, "sku": p.sku, "barcode": p.barcode, "unit": p.unit,
            "location_id": line.location_id, "location_code": idx.full_code(line.location_id) if line.location_id in idx.locations else None,
            "system_qty": line.system_qty, "counted_qty": line.counted_qty, "expected_qty": expected, "diff": fdiff,
            "current_qty": float(cur), "final_qty": None if final is None else float(final),
            "counted_at": line.declared_count_at or line.counted_at, "declared_count_at": line.declared_count_at,
            "recorded_at": line.counted_at, "count_source": line.count_source,
            "in_before_count": in_b, "out_before_count": out_b, "in_after_count": in_a, "out_after_count": out_a,
            "moved_since_open": bool(in_b or out_b or in_a or out_a),
            "movement_note": _note(p.unit, timed, in_b, out_b, in_a, out_a),
            "state": state, "state_reason": reason, "state_reason_text": REASON_TEXT.get(reason), "approved_at": line.approved_at,
            "line_status": "uncounted" if line.counted_qty is None else ("pending" if fdiff is None else ("match" if fdiff == 0 else ("surplus" if fdiff > 0 else "shortage"))),
            "unit_price": line.unit_price if show_value else None,
            "diff_value": round(fdiff * (line.unit_price or 0), 2) if (fdiff is not None and show_value) else None,
        })
    return paged(items, total, pg, size, stocktake=_header(st, idx), summary=_summary(db, st.id, show_value))


@router.put("/{stocktake_id}/counts")
def set_counts(
    stocktake_id: int, payload: CountsIn,
    db: Session = Depends(get_db), current_user: models.User = Depends(auth.require_permission("stocktake.manage")),
):
    """
    إدخال/تعديل الكميات المعدودة (دفعة حتى 1000 سطر). counted_qty=null يمسح العدّ. أول إدخال بيحوّل الحالة لـ counting.
    كل عدّ بيتسجّل له وقت العد (cutoff) والمتوقع وقتها. سطر معدود بالفعل لازم kind: correction (تصحيح كتابة: العدد بس، الوقت والمتوقع ثابتين)
    أو recount (إعادة عد فعلية: وقت ومتوقع جديدين). السطر اللي اتسوّى (اعتماد جزئي) مقفول (409).
    """
    st = _get(db, stocktake_id)
    if st.status not in EDITABLE:
        raise HTTPException(status_code=409, detail="الجرد مقفول للتعديل (ارجعه للعدّ الأول)")
    entries = {c.line_id: c for c in payload.counts}
    lines = {l.id: l for l in db.query(SL).filter(SL.stocktake_id == st.id, SL.id.in_(list(entries))).all()} if entries else {}
    missing = [i for i in entries if i not in lines]
    if missing:
        raise HTTPException(status_code=400, detail=f"أسطر مش تابعة للجرد ده: {missing[:5]}")
    settled = [i for i in entries if lines[i].approved_at is not None]
    if settled:
        raise HTTPException(status_code=409, detail=f"السطور {settled[:5]} اتسوّت بالفعل ومينفعش تتعدّل")
    existing = {i: lines[i].counted_qty is not None for i in entries}
    need_kind = [i for i, c in entries.items() if c.counted_qty is not None and existing[i] and c.kind is None]
    if need_kind:
        raise HTTPException(status_code=400, detail=f"السطور {need_kind[:5]} معدودة بالفعل: حدّد نوع التعديل (kind): correction = تصحيح خطأ كتابة، recount = إعادة عد فعلية")
    for i, c in entries.items():
        if c.declared_count_at is not None and c.counted_qty is not None:
            if existing[i] and c.kind == "correction":
                raise HTTPException(status_code=400, detail=f"السطر {i}: تصحيح الكتابة مينفعش يغيّر وقت العد (استخدم recount)")
            if lines[i].snapshot_seq is None:
                raise HTTPException(status_code=400, detail=f"السطر {i} من جلسة قديمة: العد لازم يتسجل دلوقتي من غير وقت معلن")
    declared = {i: _declared(st, c.declared_count_at) for i, c in entries.items() if c.declared_count_at is not None and c.counted_qty is not None}
    now = now_cairo()
    groups = defaultdict(list)
    for i, c in entries.items():
        l = lines[i]
        if c.counted_qty is None:
            _clear_count(l)
            continue
        l.counted_qty = float(q3(c.counted_qty))
        if existing[i] and c.kind == "correction":
            continue
        groups[declared.get(i)].append(l)
    for when, group in groups.items():
        _stamp(db, group, when, now)
    if st.status == "draft" and entries:
        st.status = "counting"
    db.commit()
    return {"updated": len(entries), "status": st.status}


@router.post("/{stocktake_id}/lines", status_code=201)
def add_line(
    stocktake_id: int, payload: LineIn,
    db: Session = Depends(get_db), current_user: models.User = Depends(auth.require_permission("stocktake.manage")),
):
    """إضافة صنف لقيته في مكان من نطاق الجرد ومكنش ليه سطر. الكمية الأصلية = رصيد المكان لحظة الإضافة (مع seq في نفس الـ statement)،
    والعد بيتسجل في نفس اللحظة (المتوقع = الأصلية)، فمفيش حركة بتتحسب مرتين (مثلًا تحويل وصل المكان ده بعد فتح الجلسة)."""
    st = _get(db, stocktake_id)
    if st.status not in EDITABLE:
        raise HTTPException(status_code=409, detail="الجرد مقفول للتعديل")
    idx = LocationIndex(db)
    scope = idx.scope_ids(st.warehouse_id, st.location_id)
    if payload.location_id not in idx.locations or payload.location_id not in scope:
        raise HTTPException(status_code=400, detail="المكان ده خارج نطاق الجرد")
    if not idx.is_leaf(payload.location_id):
        raise HTTPException(status_code=400, detail="حدد المكان النهائي")
    p = db.get(models.Product, payload.product_id)
    if not p:
        raise HTTPException(status_code=404, detail="المنتج مش موجود")
    if db.query(SL.id).filter(SL.stocktake_id == st.id, SL.product_id == p.id, SL.location_id == payload.location_id).first():
        raise HTTPException(status_code=409, detail="الصنف ده موجود بالفعل في الجرد في المكان ده")
    qty, seq = _baseline(db, p.id, payload.location_id)
    line = SL(stocktake_id=st.id, product_id=p.id, location_id=payload.location_id, system_qty=qty, snapshot_seq=seq,
              counted_qty=float(q3(payload.counted_qty)), cutoff_seq=seq, expected_qty=float(q3(qty)),
              counted_at=now_cairo(), count_source="app", unit_price=p.price)
    db.add(line)
    if st.status == "draft":
        st.status = "counting"
    db.commit()
    return {"line_id": line.id}


@router.post("/{stocktake_id}/submit")
def submit_for_review(
    stocktake_id: int,
    db: Session = Depends(get_db), current_user: models.User = Depends(auth.require_permission("stocktake.manage")),
):
    st = _get(db, stocktake_id)
    if not db.query(SL.id).filter(SL.stocktake_id == st.id, SL.counted_qty.isnot(None)).first():
        raise HTTPException(status_code=400, detail="مفيش أي كمية معدودة - أدخل العدّ الأول")
    _transition(db, st, EDITABLE, "review")
    audit(db, current_user, "stocktake", st.id, "submit", None)
    db.commit()
    return {"status": st.status}


@router.post("/{stocktake_id}/reopen")
def reopen(
    stocktake_id: int,
    db: Session = Depends(get_db), current_user: models.User = Depends(auth.require_permission("stocktake.manage")),
):
    st = _get(db, stocktake_id)
    _transition(db, st, ("review",), "counting")
    audit(db, current_user, "stocktake", st.id, "reopen", None)
    db.commit()
    return {"status": st.status}


@router.post("/{stocktake_id}/cancel")
def cancel(
    stocktake_id: int, payload: Optional[CancelIn] = None,
    db: Session = Depends(get_db), current_user: models.User = Depends(auth.require_permission("stocktake.manage")),
):
    """إلغاء الجلسة (مفيش أي تسوية بتحصل). سبب الإلغاء اختياري."""
    st = _get(db, stocktake_id)
    if db.query(SL.id).filter(SL.stocktake_id == st.id, SL.approved_at.isnot(None)).first():
        raise HTTPException(status_code=409, detail="في سطور اتسوّت بالفعل (اعتماد جزئي): مينفعش تتلغي الجلسة")
    reason = ((payload.reason if payload else None) or "").strip() or None
    _transition(db, st, ("draft", "counting", "review"), "cancelled", cancel_reason=reason,
                cancelled_by_username=current_user.username, cancelled_at=now_cairo())
    audit(db, current_user, "stocktake", st.id, "cancel", {"reason": reason} if reason else None)
    db.commit()
    return {"status": st.status}


# ---------------------------------------------------------------- Excel
_EXPORT_COLS = ["رقم السطر", "المنتج", "SKU", "الباركود", "الموقع", "الكمية بالنظام", "الكمية المعدودة"]


@router.get("/{stocktake_id}/export")
def export_sheet(
    stocktake_id: int,
    db: Session = Depends(get_db), current_user: models.User = Depends(auth.require_permission("stocktake.manage")),
):
    """كشف جرد Excel: املا عمود (الكمية المعدودة) وارفعه تاني. الاستيراد بيطابق بـ (رقم السطر)."""
    st = _get(db, stocktake_id)
    idx = LocationIndex(db)
    P = models.Product
    rows = db.query(SL, P).join(P, P.id == SL.product_id).filter(SL.stocktake_id == st.id).order_by(SL.id).limit(excel_io.MAX_EXPORT_ROWS).all()
    data = [
        {"رقم السطر": l.id, "المنتج": p.name, "SKU": p.sku, "الباركود": p.barcode,
         "الموقع": idx.full_code(l.location_id) if l.location_id in idx.locations else None,
         "الكمية بالنظام": l.system_qty, "الكمية المعدودة": l.counted_qty}
        for l, p in rows
    ]
    df = pd.DataFrame(data, columns=_EXPORT_COLS)
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as writer:
        df.pipe(excel_io._safe_df).to_excel(writer, index=False, sheet_name="الجرد")
    buf.seek(0)
    return StreamingResponse(
        buf, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename=stocktake_{st.id}.xlsx"},
    )


@router.post("/{stocktake_id}/import")
def import_counts(
    stocktake_id: int, file: UploadFile = File(...), declared_count_at: Optional[str] = Form(None),
    db: Session = Depends(get_db), current_user: models.User = Depends(auth.require_permission("stocktake.manage")),
):
    """
    استيراد الكميات المعدودة من كشف الجرد. أخطاء الصفوف بشكل {row, column, message}؛ الصفوف السليمة بتتحفظ.
    declared_count_at (اختياري): وقت العد الفعلي بتاع الورقة. وقت التصدير أو الاستيراد **مش** بيتحسب وقت عد تلقائيًا:
    من غيره الأعداد بتتحفظ بس السطور بتفضل معلّقة للمراجعة (no_count_time) لحد ما الوقت يتحدد أو يتعاد العد في التطبيق.
    """
    st = _get(db, stocktake_id)
    if st.status not in EDITABLE:
        raise HTTPException(status_code=409, detail="الجرد مقفول للتعديل")
    declared_at = None
    if declared_count_at and declared_count_at.strip():
        try:
            declared_at = _declared(st, datetime.fromisoformat(declared_count_at.strip()))
        except ValueError:
            raise HTTPException(status_code=400, detail="وقت العد غير صالح (استخدم صيغة 2026-11-27T14:30)")
    if not (file.filename or "").lower().endswith(".xlsx"):
        raise HTTPException(status_code=400, detail="لازم الملف يكون Excel بصيغة .xlsx")
    content = file.file.read(excel_io.MAX_UPLOAD_BYTES + 1)
    if len(content) > excel_io.MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="الملف كبير جدًا (الحد الأقصى 10 ميجا)")
    excel_io._validate_xlsx_container(content)
    try:
        df = pd.read_excel(io.BytesIO(content), dtype=str)
    except Exception:
        raise HTTPException(status_code=400, detail="مقدرش أقرأ الملف، اتأكد إنه شيت اكسل سليم")
    if len(df) > MAX_LINES:
        raise HTTPException(status_code=400, detail="الملف فيه صفوف كتير")
    df.columns = [str(c).strip() for c in df.columns]
    if "رقم السطر" not in df.columns or "الكمية المعدودة" not in df.columns:
        raise HTTPException(status_code=400, detail="الملف لازم يحتوي على عمودي (رقم السطر) و(الكمية المعدودة) - نزّل كشف الجرد من الصفحة")
    errors = excel_io._ImportErrors()
    lines = {l.id: l for l in db.query(SL).filter(SL.stocktake_id == st.id).all()}
    applied = 0
    seen, to_stamp, no_time = set(), [], []
    for i, row in df.iterrows():
        rn = i + 2
        lid_raw, qty_raw = excel_io._clean(row.get("رقم السطر")), row.get("الكمية المعدودة")
        if lid_raw is None:
            errors.add(rn, "رقم السطر", "رقم السطر فاضي")
            continue
        try:
            lid = int(float(lid_raw))
        except (ValueError, TypeError):
            errors.add(rn, "رقم السطر", "رقم السطر غير صالح")
            continue
        line = lines.get(lid)
        if line is None:
            errors.add(rn, "رقم السطر", f"السطر ({lid}) مش تابع للجرد ده")
            continue
        if lid in seen:
            errors.add(rn, "رقم السطر", f"السطر ({lid}) مكرر في الملف")
            continue
        seen.add(lid)
        if pd.isna(qty_raw) or not str(qty_raw).strip():
            continue  # فاضي = سيبه زي ما هو
        qty = excel_io._strict_num(qty_raw)
        if qty is None or qty < 0 or qty > 1e9:
            errors.add(rn, "الكمية المعدودة", "الكمية لازم تكون رقم صحيح وموجب")
            continue
        if line.approved_at is not None:
            errors.add(rn, "رقم السطر", f"السطر ({lid}) اتسوّى بالفعل ومينفعش يتعدّل")
            continue
        if declared_at is not None and line.snapshot_seq is None:
            errors.add(rn, "رقم السطر", f"السطر ({lid}) من جلسة قديمة: العد لازم يتسجل دلوقتي من غير وقت معلن")
            continue
        line.counted_qty = float(q3(qty))     # الاستيراد بيعتبر كل صف إعادة عد (من غير kind)
        (to_stamp if declared_at is not None else no_time).append(line)
        applied += 1
    now = now_cairo()
    if to_stamp:
        _stamp(db, to_stamp, declared_at, now)
    for l in no_time:
        _mark_no_time(l, now)
    if st.status == "draft" and applied:
        st.status = "counting"
    audit(db, current_user, "stocktake", st.id, "import_counts", {"applied": applied, "errors": errors.total, "declared": bool(declared_at)})
    db.commit()
    return {"applied": applied, "errors": errors.items, "errors_total": errors.total, "errors_truncated": errors.truncated, "status": st.status}


# ---------------------------------------------------------------- الاعتماد
@router.post("/{stocktake_id}/approve")
def approve(
    stocktake_id: int,
    db: Session = Depends(get_db), current_user: models.User = Depends(auth.require_permission("stocktake.approve")),
):
    """
    اعتماد الجرد وتسوية الأرصدة (set_location_quantity) في transaction واحدة. **اعتماد جزئي**: السطور السليمة (state=ready) بتتسوّى وبتتقفل،
    والمشكوك فيها (review + reason) بتفضل معلّقة والجلسة بتفضل review. التسوية = (المعدود - المتوقع وقت العد) على الرصيد الحالي المقفول،
    فحركات بعد العد بتتحفظ. لو مفيش ولا سطر سليم والباقي معلّق: 409 برسالة فيها كل الأسباب ومفيش حاجة بتتغيّر.
    الاعتماد المتزامن بيتمنع بقفل صف الجلسة (UPDATE ... WHERE status='review')، وسطر اتسوّى مرة مبيتسوّاش تاني.
    """
    def _tx():
        st = _get(db, stocktake_id)
        # قفل الجلسة: أي اعتماد تاني بيستنى ويلاقي السطور اتسوّت. rowcount != 1 يعني الحالة مش review
        res = db.execute(update(S).where(S.id == st.id, S.status == "review").values(status="review"), execution_options={"synchronize_session": False})
        if res.rowcount != 1:
            db.rollback()
            current = db.query(S.status).filter(S.id == st.id).scalar()
            if current == "approved":
                raise HTTPException(status_code=409, detail=f"الجرد ده بالفعل ({STATUS_LABEL['approved']}) - مفيش حاجة اتطبقت تاني")
            raise HTTPException(status_code=409, detail="حالة الجرد اتغيّرت - حدّث الصفحة وجرّب تاني")
        now = now_cairo()
        uncounted = db.query(func.count(SL.id)).filter(SL.stocktake_id == st.id, SL.counted_qty.is_(None)).scalar() or 0
        lines = (db.query(SL).filter(SL.stocktake_id == st.id, SL.counted_qty.isnot(None), SL.approved_at.is_(None))
                 .order_by(SL.product_id, SL.location_id).all())
        lock_products(db, sorted({l.product_id for l in lines}))
        near = _near_count_time(db, lines)
        names = {p.id: p.name for p in db.query(models.Product.id, models.Product.name).filter(
            models.Product.id.in_({l.product_id for l in lines})).all()} if lines else {}
        idx = LocationIndex(db)
        ready, pending = [], []
        for l in lines:
            on_hand, reserved = inventory.location_balances(db, l.product_id, l.location_id)     # الرصيد الحالي (بقفل)
            state, reason, diff, target = _classify(l, on_hand, reserved, l.id in near)
            code = idx.full_code(l.location_id) if l.location_id in idx.locations else str(l.location_id)
            if state == "ready":
                ready.append((l, diff, target, on_hand, code))
            else:
                pending.append({"line_id": l.id, "product_id": l.product_id, "product_name": names.get(l.product_id), "location_code": code,
                                "reason": reason, "reason_text": _problem_text(names.get(l.product_id), code, reason, on_hand, diff, target, reserved)})
        if pending and not ready:
            db.rollback()
            raise HTTPException(status_code=409, detail="مينفعش نعتمد الجرد: " + "؛ ".join(x["reason_text"] for x in pending))
        shortage = surplus = 0.0
        adjusted = 0
        for l, diff, target, on_hand, code in ready:
            if diff != 0:
                inventory.set_location_quantity(db, l.product_id, l.location_id, target, kind="stocktake", ref=f"stocktake:{st.id}")
                d = float(diff)
                adjusted += 1
                surplus += max(d, 0)
                shortage += max(-d, 0)
                # سجل تدقيق مستقل لكل (منتج + موقع): الرصيد قبل/بعد في الموقع نفسه، والقيمة بسعر البيع المحفوظ وقت اللقطة
                db.add(models.QuantityAdjustment(
                    product_id=l.product_id, old_quantity=float(on_hand), new_quantity=float(target), difference=d,
                    changed_by_id=current_user.id, changed_by_username=current_user.username,
                    reason=f"جرد #{st.id}", date=now,
                    location_id=l.location_id, location_code=code, stocktake_id=st.id,
                    unit_price=l.unit_price, value_difference=round(d * float(l.unit_price), 2) if l.unit_price is not None else None,
                ))
            l.approved_at, l.final_qty = now, float(target)
        partial = bool(pending)
        if not partial:
            _transition(db, st, ("review",), "approved", approved_by_id=current_user.id, approved_by_username=current_user.username, approved_at=now)
        audit(db, current_user, "stocktake", st.id, "approve_partial" if partial else "approve",
              {"lines_adjusted": adjusted, "lines_settled": len(ready), "pending_lines": len(pending), "uncounted_lines": int(uncounted),
               "surplus_qty": round(surplus, 3), "shortage_qty": round(shortage, 3)})
        db.commit()
        db.refresh(st)
        return st, adjusted, len(ready), int(uncounted), pending

    st, adjusted, settled, uncounted, pending = inventory.with_retry(db, _tx)
    return {"status": st.status, "approved_by": st.approved_by_username, "approved_at": st.approved_at, "partial": bool(pending),
            "lines_adjusted": adjusted, "lines_settled": settled, "uncounted_lines": uncounted, "pending_lines": pending}


@router.get("/{stocktake_id}/adjustments")
def stocktake_adjustments(
    stocktake_id: int,
    db: Session = Depends(get_db), current_user: models.User = Depends(auth.require_permission("stocktake.manage")),
):
    """سجل التسوية التفصيلي لجلسة معتمدة: سطر لكل منتج+موقع (قبل/بعد/الفرق/القيمة/المستخدم/السبب/التاريخ)."""
    _get(db, stocktake_id)
    show_value = permissions.has_permission(current_user, "finance.view")
    A, P = models.QuantityAdjustment, models.Product
    rows = (
        db.query(A, P.name, P.sku).join(P, P.id == A.product_id)
        .filter(A.stocktake_id == stocktake_id).order_by(A.id).all()
    )
    return {"items": [{
        "id": a.id, "product_id": a.product_id, "product_name": name, "sku": sku,
        "location_id": a.location_id, "location_code": a.location_code,
        "old_quantity": a.old_quantity, "new_quantity": a.new_quantity, "difference": a.difference,
        "unit_price": a.unit_price if show_value else None,
        "value_difference": a.value_difference if show_value else None,
        "stocktake_id": a.stocktake_id, "changed_by": a.changed_by_username, "reason": a.reason, "date": a.date,
    } for a, name, sku in rows]}
