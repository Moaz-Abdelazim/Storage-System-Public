from pydantic import BaseModel, Field, field_validator

from .barcode import normalize_barcode
from datetime import datetime
from typing import Annotated, Literal, Optional, List

# أرقام محدودة ومنتهية: بتمنع NaN / Infinity (كانت بتعدّي فحص "الكمية أكبر من صفر" وتبوّظ المخزون)
# الحد الأقصى = أكبر قيمة بتتخزن في DECIMAL(14,3) (11 رقم صحيح) - قيمة أكبر كانت هتفشل في الـ DB
Num = Annotated[float, Field(allow_inf_nan=False, ge=-99_999_999_999, le=99_999_999_999)]
NonNegNum = Annotated[float, Field(allow_inf_nan=False, ge=0, le=99_999_999_999)]


# ---------- Auth ----------
def _clean_username(value: str) -> str:
    value = (value or "").strip()
    if not (3 <= len(value) <= 50):
        raise ValueError("اسم المستخدم لازم يكون من 3 لـ 50 حرف")
    if any(ch.isspace() or ord(ch) < 32 for ch in value):
        raise ValueError("اسم المستخدم ما ينفعش يحتوي على مسافات أو رموز تحكم")
    return value


class LoginRequest(BaseModel):
    username: str = Field(max_length=50)
    password: str = Field(max_length=128)


class Token(BaseModel):
    access_token: str = ""  # فاضي: التوكن في HttpOnly cookie ومش بيتبعت في الـ body
    token_type: str = "cookie"
    username: str
    role: str  # اسم الدور (للتوافق مع الواجهة القديمة)
    role_id: int
    is_admin: bool = False
    permissions: List[str] = []


class UserOut(BaseModel):
    id: int
    username: str
    full_name: Optional[str] = None
    role_id: int
    role_name: str
    is_admin: bool
    is_active: bool
    created_at: Optional[datetime] = None

    class Config:
        from_attributes = True


class MeOut(BaseModel):
    id: int
    username: str
    full_name: Optional[str] = None
    role: str
    role_id: int
    is_admin: bool
    is_active: bool = True
    role_active: bool = True  # false = دور المستخدم موقوف (الواجهة بتعرض رسالة وتخرّجه)
    permissions: List[str]


class RoleIn(BaseModel):
    name: str = Field(min_length=1, max_length=50)
    description: Optional[str] = Field(default=None, max_length=255)
    permissions: List[str] = []

    @field_validator("name")
    @classmethod
    def _name(cls, v):
        v = " ".join((v or "").split())
        if len(v) < 2:
            raise ValueError("اسم الدور لازم يكون حرفين على الأقل")
        return v

    @field_validator("description")
    @classmethod
    def _desc(cls, v):
        v = (v or "").strip()
        return v or None


class RoleActiveSet(BaseModel):
    is_active: bool


def _check_password_strength(value: str) -> str:
    if len(value) < 8:
        raise ValueError("كلمة المرور لازم تكون 8 حروف على الأقل")
    if len(value.encode("utf-8")) > 72:
        raise ValueError("كلمة المرور طويلة جدًا (أقصى حاجة 72 بايت)")
    if value.strip() == "" or value.lower() in {"password", "12345678", "123456789", "admin123", "11111111"}:
        raise ValueError("كلمة المرور ضعيفة جدًا")
    return value


class UserCreate(BaseModel):
    username: str
    password: str
    full_name: Optional[str] = Field(default=None, max_length=100)
    role_id: int

    @field_validator("username")
    @classmethod
    def _un(cls, v):
        return _clean_username(v)

    @field_validator("password")
    @classmethod
    def _pw(cls, v):
        return _check_password_strength(v)


class UserUpdate(BaseModel):
    username: Optional[str] = None
    password: Optional[str] = None
    full_name: Optional[str] = Field(default=None, max_length=100)
    role_id: Optional[int] = None
    is_active: Optional[bool] = None

    @field_validator("username")
    @classmethod
    def _un(cls, v):
        return None if v in (None, "") else _clean_username(v)

    @field_validator("password")
    @classmethod
    def _pw(cls, v):
        return None if v in (None, "") else _check_password_strength(v)


# ---------- Category ----------
class CategoryCreate(BaseModel):
    name: str = Field(max_length=100)


class CategoryUpdate(BaseModel):
    name: str = Field(max_length=100)


class CategoryOut(BaseModel):
    id: int
    name: str
    created_at: datetime

    class Config:
        from_attributes = True


# ---------- Brand ----------
class BrandCreate(BaseModel):
    name: str = Field(max_length=100)


class BrandUpdate(BaseModel):
    name: str = Field(max_length=100)


class BrandOut(BaseModel):
    id: int
    name: str
    created_at: datetime

    class Config:
        from_attributes = True


# ---------- Supplier ----------
class SupplierBase(BaseModel):
    name: str = Field(min_length=1, max_length=150)
    phone: Optional[str] = Field(default=None, max_length=30)
    address: Optional[str] = Field(default=None, max_length=255)
    notes: Optional[str] = Field(default=None, max_length=5000)


class SupplierCreate(SupplierBase):
    pass


class SupplierOut(SupplierBase):
    id: int
    created_at: datetime
    invoices_count: int = 0
    total_quantity: float = 0

    class Config:
        from_attributes = True


# ---------- Recipient ----------
class RecipientBase(BaseModel):
    name: str = Field(min_length=1, max_length=150)
    phone: Optional[str] = Field(default=None, max_length=30)
    address: Optional[str] = Field(default=None, max_length=255)
    notes: Optional[str] = Field(default=None, max_length=5000)


class RecipientCreate(RecipientBase):
    pass


class RecipientOut(RecipientBase):
    id: int
    created_at: datetime
    invoices_count: int = 0
    total_quantity: float = 0

    class Config:
        from_attributes = True


# ---------- Locations ----------
class WarehouseCreate(BaseModel):
    name: str
    code: str


class DefaultLocationSet(BaseModel):
    location_id: Optional[int] = None  # None = إلغاء مكان الاستلام الافتراضي


class WarehouseUpdate(BaseModel):
    name: Optional[str] = None
    code: Optional[str] = None


class LocationCreate(BaseModel):
    name: str = Field(max_length=100)
    code: str = Field(max_length=30)
    type: Optional[str] = Field(default=None, max_length=50)
    parent_id: Optional[int] = None      # لو موجود بيبقى هو الـ parent (والمخزن بيتحدد منه تلقائيًا)
    warehouse_id: Optional[int] = None   # لازم لو مفيش parent_id (موقع على مستوى المخزن مباشرة)


class LocationUpdate(BaseModel):
    name: Optional[str] = None
    code: Optional[str] = None
    type: Optional[str] = None


class ProductLocationIn(BaseModel):
    location_id: int
    quantity: NonNegNum


class ProductLocationOut(BaseModel):
    location_id: int
    full_code: str
    warehouse_id: Optional[int] = None
    warehouse_code: Optional[str] = None
    warehouse_name: Optional[str] = None
    location_name: Optional[str] = None
    quantity: float            # on_hand: الفعلي في المكان
    reserved: float = 0.0      # محجوز لإذونات صرف حالتها reserved
    available: float = 0.0     # الفعلي - المحجوز


class ProductLocationsSet(BaseModel):
    locations: List[ProductLocationIn]
    reason: Optional[str] = None


class TransferCreate(BaseModel):
    product_id: int
    from_location_id: int
    to_location_id: int
    quantity: Num
    notes: Optional[str] = Field(default=None, max_length=1000)


# ---------- Product ----------
class ProductBase(BaseModel):
    sku: Optional[str] = Field(default=None, max_length=50)
    barcode: Optional[str] = None
    name: str = Field(min_length=1, max_length=150)
    category_id: Optional[int] = None
    brand_id: Optional[int] = None
    unit: Optional[str] = Field(default="قطعة", max_length=30)
    price: NonNegNum = 0.0
    min_quantity: NonNegNum = 0.0

    @field_validator("barcode", mode="before")
    @classmethod
    def _barcode(cls, v):
        return normalize_barcode(v)


class ProductCreate(ProductBase):
    quantity: NonNegNum = 0.0  # كمية "من غير موقع محدد" (اختيارية) - بتتضاف على كميات المواقع لو اتحددت
    locations: List[ProductLocationIn] = []


class ProductUpdate(BaseModel):
    # barcode: غير مرسل = من غير تغيير، null أو "" = مسح الباركود
    barcode: Optional[str] = None
    name: Optional[str] = Field(default=None, min_length=1, max_length=150)
    category_id: Optional[int] = None
    brand_id: Optional[int] = None
    unit: Optional[str] = Field(default=None, max_length=30)
    price: Optional[NonNegNum] = None
    min_quantity: Optional[NonNegNum] = None

    @field_validator("barcode", mode="before")
    @classmethod
    def _barcode(cls, v):
        return normalize_barcode(v)


class ProductOut(BaseModel):
    id: int
    sku: Optional[str] = None
    barcode: Optional[str] = None
    name: str
    category_id: Optional[int] = None
    category_name: Optional[str] = None
    brand_id: Optional[int] = None
    brand_name: Optional[str] = None
    unit: Optional[str] = None
    price: float
    quantity: float            # on_hand (الرصيد الفعلي) - المعنى ما اتغيرش
    reserved: float = 0.0      # إجمالي المحجوز
    available: float = 0.0     # on_hand - reserved
    min_quantity: float
    created_at: Optional[datetime] = None
    updated_at: datetime
    is_active: bool = True
    has_image: bool = False
    image_url: Optional[str] = None    # الصورة الأساسية (صفحة التفاصيل) - مسار نسبي بيتحمّل من نفس الـ API بالكوكي
    thumb_url: Optional[str] = None    # Thumbnail صغيرة (جدول المنتجات)
    locations: List[ProductLocationOut] = []
    unassigned_quantity: float = 0.0   # الجزء من الكمية الإجمالية اللي مش متحدد له موقع
    scoped_quantity: Optional[float] = None  # الكمية جوه الموقع المفلتر عليه (لو فيه فلتر)

    class Config:
        from_attributes = True


class ProductActiveSet(BaseModel):
    is_active: bool


class QuantityAdjustmentCreate(BaseModel):
    location_id: int            # المكان اللي بنصحّح كميته (تصحيح جرد)
    new_quantity: NonNegNum     # الكمية الفعلية في المكان ده
    reason: Optional[str] = Field(default=None, max_length=1000)


# ---------- مفتاح منع التكرار ----------
import re as _re

_IDEM_RE = _re.compile(r"^[A-Za-z0-9\-]{8,36}$")


def _clean_idem(value):
    if value is None or value == "":
        return None
    value = str(value).strip()
    if not _IDEM_RE.match(value):
        raise ValueError("مفتاح منع التكرار غير صالح")
    return value


class VoidRequest(BaseModel):
    reason: str = Field(min_length=1, max_length=500)
    recreate: bool = False  # صادر بس: "إلغاء وإعادة إنشاء" (نسخة جديدة كعرض سعر)

    @field_validator("reason")
    @classmethod
    def _reason(cls, v):
        v = (v or "").strip()
        if len(v) < 3:
            raise ValueError("سبب الإلغاء لازم يكون 3 حروف على الأقل")
        return v


# ---------- Stock In (إذن إضافة: completed / voided بس) ----------
class StockInItemCreate(BaseModel):
    product_id: int
    quantity: Num
    unit_price: Optional[NonNegNum] = None
    # الصنف بيدخل مخزن (warehouse_id) فيتحط في مكان الاستلام الافتراضي بتاعه، أو مكان محدد (location_id) لو اتحدد
    warehouse_id: Optional[int] = None
    location_id: Optional[int] = None


class StockInInvoiceCreate(BaseModel):
    supplier_id: Optional[int] = None
    notes: Optional[str] = Field(default=None, max_length=5000)
    items: List[StockInItemCreate] = Field(max_length=500)
    idempotency_key: Optional[str] = None

    _idem = field_validator("idempotency_key", mode="before")(lambda cls, v: _clean_idem(v))


class StockInItemOut(BaseModel):
    id: int
    product_id: int
    product_name: Optional[str] = None
    quantity: float
    unit_price: Optional[float] = None
    location_id: Optional[int] = None
    location_code: Optional[str] = None


class StockInInvoiceOut(BaseModel):
    id: int
    supplier_id: Optional[int] = None
    supplier_name: Optional[str] = None
    received_by_id: Optional[int] = None
    received_by_name: Optional[str] = None
    date: datetime
    notes: Optional[str] = None
    items: List[StockInItemOut] = []
    items_total: int = 0  # إجمالي عدد الأصناف في المستند (ممكن يكون أكبر من طول items لو معروضة مختصرة)
    total_value: Optional[float] = 0.0  # إجمالي قيمة المستند كاملة. null لو المستخدم ملوش finance.view (سعر شراء)
    status: str = "completed"  # completed / voided
    voided_at: Optional[datetime] = None
    voided_by_name: Optional[str] = None
    void_reason: Optional[str] = None


# ---------- Stock Out (إذن صرف: quote → reserved → completed، voided) ----------
class StockOutItemCreate(BaseModel):
    product_id: int
    quantity: Num
    unit_price: Optional[NonNegNum] = None  # بيتتجاهل: السعر دايمًا من سعر المنتج (وقت إنشاء العرض)
    location_id: Optional[int] = None       # مطلوب للحجز والصرف الفعلي؛ اختياري في عرض السعر


class StockOutInvoiceCreate(BaseModel):
    recipient_id: Optional[int] = None
    notes: Optional[str] = Field(default=None, max_length=5000)
    items: List[StockOutItemCreate] = Field(max_length=500)
    # quote = عرض سعر (من غير أي تأثير على المخزون)، reserved = حجز (بيقلل المتاح بس)، completed = صرف مباشر (الافتراضي)
    status: Literal["quote", "reserved", "completed"] = "completed"
    # الخصم نسبة أو مبلغ، والضريبة **نسبة % فقط**. الحساب والفاليديشن في الباك اند.
    discount_type: Optional[Literal["amount", "percent"]] = None
    discount_value: Optional[Num] = None
    tax_type: Optional[Literal["percent", "default"]] = None  # default = نسبة الضريبة الافتراضية من الإعدادات (بتتثبّت % على المستند وقت الحفظ)
    tax_value: Optional[Num] = None
    idempotency_key: Optional[str] = None

    _idem = field_validator("idempotency_key", mode="before")(lambda cls, v: _clean_idem(v))


class StockOutInvoiceUpdate(BaseModel):
    """تعديل عرض سعر أو حجز: بنفس شكل الإنشاء (الأصناف بتتبدّل كلها) من غير الحالة."""
    recipient_id: Optional[int] = None
    notes: Optional[str] = Field(default=None, max_length=5000)
    items: List[StockOutItemCreate] = Field(max_length=500)
    discount_type: Optional[Literal["amount", "percent"]] = None
    discount_value: Optional[Num] = None
    tax_type: Optional[Literal["percent", "default"]] = None  # default = نسبة الضريبة الافتراضية من الإعدادات (بتتثبّت % على المستند وقت الحفظ)
    tax_value: Optional[Num] = None


class ReserveItemLocation(BaseModel):
    item_id: int
    location_id: int


class ReserveRequest(BaseModel):
    """تحويل عرض سعر لحجز. اختياري: تحديد/تغيير مكان السحب لأسطر معيّنة قبل الحجز."""
    locations: List[ReserveItemLocation] = []


class StockOutItemOut(BaseModel):
    id: int
    product_id: int
    product_name: Optional[str] = None
    quantity: float
    unit_price: Optional[float] = None
    location_id: Optional[int] = None
    location_code: Optional[str] = None


class StockOutInvoiceOut(BaseModel):
    id: int
    recipient_id: Optional[int] = None
    recipient_name: Optional[str] = None
    delivered_by_id: Optional[int] = None
    delivered_by_name: Optional[str] = None
    date: datetime
    notes: Optional[str] = None
    items: List[StockOutItemOut] = []
    items_total: int = 0  # إجمالي عدد الأصناف في المستند (ممكن يكون أكبر من طول items لو معروضة مختصرة)
    total_value: Optional[float] = 0.0  # إجمالي قيمة الأصناف قبل الخصم (نفس subtotal)
    status: str = "completed"  # quote / reserved / completed / voided
    discount_type: Optional[str] = None
    discount_value: Optional[float] = None
    tax_type: Optional[str] = None
    tax_value: Optional[float] = None
    subtotal: Optional[float] = None       # إجمالي قيمة الأصناف قبل الخصم
    discount_amount: float = 0.0
    net_amount: Optional[float] = None     # صافي قيمة الأصناف بعد الخصم (subtotal - discount)
    tax_amount: float = 0.0                # على صافي القيمة بعد الخصم
    grand_total: Optional[float] = None    # الإجمالي = net + tax
    completed_at: Optional[datetime] = None
    voided_at: Optional[datetime] = None
    voided_by_name: Optional[str] = None
    void_reason: Optional[str] = None
    copied_from_id: Optional[int] = None
    recreated_invoice_id: Optional[int] = None  # في رد الإلغاء مع إعادة الإنشاء
