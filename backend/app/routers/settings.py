"""إعدادات التطبيق العامة: العنوان العام (PUBLIC_BASE_URL) اللي بيتثبّت في الـ QR بتاع الطباعة، ونسبة الضريبة الافتراضية لإذن الصرف. الصلاحية: settings.company."""
from typing import Optional

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from .. import auth, models, permissions
from ..database import get_db
from ..services import app_settings
from ..services.audit import audit

router = APIRouter(prefix="/api/settings", tags=["Settings"])


class PublicUrlIn(BaseModel):
    public_base_url: Optional[str] = Field(default=None, max_length=255)


class TaxRateIn(BaseModel):
    default_tax_rate: Optional[float] = Field(default=None, ge=0, le=100)  # فاضي أو 0 = مفيش نسبة افتراضية


def _view(db: Session) -> dict:
    value, source = app_settings.effective_public_base_url(db)
    return {"public_base_url": value, "source": source}


@router.get("/public-url")
def get_public_url(db: Session = Depends(get_db), current_user: models.User = Depends(auth.require_permission("settings.company"))):
    return _view(db)


@router.put("/public-url")
def put_public_url(
    payload: PublicUrlIn,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(auth.require_permission("settings.company")),
):
    """HTTPS فقط ومن غير path أو query. قيمة فاضية = مسح الإعداد (يرجع لمتغير البيئة أو لدومين الصفحة)."""
    new = app_settings.normalize_public_base_url(payload.public_base_url)
    old = app_settings.get_setting(db, app_settings.PUBLIC_URL_KEY) or ""
    app_settings.set_setting(db, app_settings.PUBLIC_URL_KEY, new, current_user)
    audit(db, current_user, "settings", app_settings.PUBLIC_URL_KEY, "update", {"before": old, "after": new})
    db.commit()
    return _view(db)


@router.get("/default-tax-rate")
def get_default_tax_rate(db: Session = Depends(get_db), current_user: models.User = Depends(auth.require_any_permission(*permissions.OUT_CREATE, "settings.company"))):
    """النسبة الافتراضية للضريبة (%) أو null. بتتقرا من فورم إذن الصرف (أي دور بيعمل صرف/عرض/حجز) ومن صفحة الإعدادات."""
    return {"default_tax_rate": app_settings.default_tax_rate(db)}


@router.put("/default-tax-rate")
def put_default_tax_rate(
    payload: TaxRateIn,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(auth.require_permission("settings.company")),
):
    """0..100 لحد خانتين. فاضي أو 0 = مسح (مفيش افتراضي). مستندات اتعملت قبل كده بتحتفظ بنسبتها (النسبة بتتثبّت على المستند وقت الحفظ)."""
    new = app_settings.normalize_tax_rate(payload.default_tax_rate)
    old = app_settings.get_setting(db, app_settings.DEFAULT_TAX_KEY) or ""
    app_settings.set_setting(db, app_settings.DEFAULT_TAX_KEY, new, current_user)
    audit(db, current_user, "settings", app_settings.DEFAULT_TAX_KEY, "update", {"before": old, "after": new or ""})
    db.commit()
    return {"default_tax_rate": app_settings.default_tax_rate(db)}
