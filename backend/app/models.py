from sqlalchemy import (
    Column, Index, Integer, String, DateTime, ForeignKey, Text, Boolean, UniqueConstraint, CheckConstraint, Numeric, LargeBinary
)
from sqlalchemy.dialects.mysql import LONGBLOB
from sqlalchemy import event
from sqlalchemy.orm import relationship
from datetime import datetime
from .database import Base
from .timezone_utils import now_cairo


# الكميات DECIMAL(14,3) والفلوس DECIMAL(14,2): دقة مضمونة في الـ DB. asdecimal=False = بتتقرا في Python كـ float
# (شكل الـ API والتقارير ما بيتغيرش)، والكتابة بتعدّي دايمًا على app/money.py (Decimal + ROUND_HALF_UP).
def Qty():
    return Numeric(14, 3, asdecimal=False)


def Money():
    return Numeric(14, 2, asdecimal=False)


class Role(Base):
    """
    دور بيحدده الأدمن (اسم + صلاحيات من الكتالوج في app/permissions.py). الدور is_system ("مدير النظام") عنده
    كل الصلاحيات ضمنيًا (مش متخزنة في role_permissions) ومينفعش يتعدّل ولا يتعطّل ولا يتمسح.
    """
    __tablename__ = "roles"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(50), unique=True, nullable=False)
    description = Column(String(255), nullable=True)
    is_active = Column(Boolean, nullable=False, default=True, server_default="1")
    is_system = Column(Boolean, nullable=False, default=False, server_default="0")
    created_at = Column(DateTime, default=now_cairo)
    updated_at = Column(DateTime, default=now_cairo, onupdate=now_cairo)

    permissions = relationship("RolePermission", back_populates="role", cascade="all, delete-orphan", passive_deletes=True)
    users = relationship("User", back_populates="role")


class RolePermission(Base):
    __tablename__ = "role_permissions"

    role_id = Column(Integer, ForeignKey("roles.id", ondelete="CASCADE"), primary_key=True)
    permission = Column(String(64), primary_key=True)

    role = relationship("Role", back_populates="permissions")


class User(Base):
    __tablename__ = "users"

    id = Column(Integer, primary_key=True, index=True)
    username = Column(String(50), unique=True, index=True, nullable=False)
    full_name = Column(String(100), nullable=True)
    password_hash = Column(String(255), nullable=False)
    role_id = Column(Integer, ForeignKey("roles.id", ondelete="RESTRICT"), nullable=False, index=True)
    is_active = Column(Boolean, default=True)
    created_at = Column(DateTime, default=now_cairo)

    role = relationship("Role", back_populates="users")
    login_logs = relationship("LoginLog", back_populates="user", foreign_keys="LoginLog.user_id")

    @property
    def is_admin(self) -> bool:
        """الأدمن = دور is_system (مفيش أي فحص نصي على اسم الدور في أي مكان)."""
        return bool(self.role is not None and self.role.is_system)

    @property
    def role_name(self) -> str:
        return self.role.name if self.role is not None else ""


class LoginLog(Base):
    """
    كل صف هنا هو أيضًا "جلسة" فعلية بتتحقق منها كل طلب للـ API (مش مجرد سجل تاريخي) -
    التوكن بياخد رقم الصف ده (session id) وقت الدخول، ولو الصف اتقفل (logout_time اتحط)
    التوكن بيبقى مرفوض على طول حتى لو لسه صالح من ناحية تاريخ الانتهاء.
    """
    __tablename__ = "login_logs"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=True)  # ممكن يبقى NULL لو الحساب اتمسح بعدين
    username = Column(String(50), nullable=True)  # نسخة من الاسم وقت الدخول - تفضل موجودة حتى لو الحساب اتمسح
    login_time = Column(DateTime, default=now_cairo)
    logout_time = Column(DateTime, nullable=True)  # وقت انتهاء الجلسة (خروج/إنهاء/انتهاء صلاحية). فاضي = لسه مفتوحة (ما لم يعدّي expires_at)
    expires_at = Column(DateTime, nullable=True)   # وقت انتهاء صلاحية التوكن (login_time + مدة التوكن) - بتحدد حالة "منتهية" من غير ما نعتمد على logout_time
    end_reason = Column(String(20), nullable=True)  # logout / expired / revoked (أدمن) / system - انظر services/sessions.py
    ip_address = Column(String(50), nullable=True)
    closed_by_id = Column(Integer, ForeignKey("users.id"), nullable=True)  # لو أدمن هو اللي قفلها بالقوة

    user = relationship("User", back_populates="login_logs", foreign_keys=[user_id])
    closed_by = relationship("User", foreign_keys=[closed_by_id])


class Category(Base):
    """تصنيفات المنتجات - قابلة للإضافة والتعديل من الواجهة."""
    __tablename__ = "categories"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(100), unique=True, nullable=False)
    created_at = Column(DateTime, default=now_cairo)

    products = relationship("Product", back_populates="category")


class Supplier(Base):
    __tablename__ = "suppliers"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(150), nullable=False)
    phone = Column(String(30), nullable=True)
    address = Column(String(255), nullable=True)
    notes = Column(Text, nullable=True)
    created_at = Column(DateTime, default=now_cairo)

    stock_in_invoices = relationship("StockInInvoice", back_populates="supplier")


class Recipient(Base):
    """الجهة اللي بتستلم البضاعة لما تخرج من المخزن (عميل / فرع / قسم)."""
    __tablename__ = "recipients"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(150), nullable=False)
    phone = Column(String(30), nullable=True)
    address = Column(String(255), nullable=True)
    notes = Column(Text, nullable=True)
    created_at = Column(DateTime, default=now_cairo)

    stock_out_invoices = relationship("StockOutInvoice", back_populates="recipient")


class Brand(Base):
    """ماركات المنتجات - نفس فكرة التصنيف بالظبط، قابلة للإضافة والتعديل من الواجهة."""
    __tablename__ = "brands"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(100), unique=True, nullable=False)
    created_at = Column(DateTime, default=now_cairo)

    products = relationship("Product", back_populates="brand")


class Product(Base):
    __tablename__ = "products"
    __table_args__ = (
        CheckConstraint("quantity >= 0", name="quantity_nonneg"),
        UniqueConstraint("barcode", name="uq_products_barcode"),  # الـ unique بيعمل index تلقائي؛ التفرّد case-insensitive بيتفحص في الـ API
    )

    id = Column(Integer, primary_key=True, index=True)
    sku = Column(String(50), unique=True, index=True, nullable=True)  # اختياري - كود داخلي للشركة
    barcode = Column(String(64), nullable=True)  # اختياري - الكود المطبوع على الملصق (نص عشان الأصفار في الأول)
    name = Column(String(150), nullable=False)
    category_id = Column(Integer, ForeignKey("categories.id"), nullable=True)
    brand_id = Column(Integer, ForeignKey("brands.id"), nullable=True)
    unit = Column(String(30), default="قطعة")
    price = Column(Money(), nullable=False, default=0.0, server_default="0")
    quantity = Column(Qty(), nullable=False, default=0.0, server_default="0")  # الكمية الحالية بالمخزن (= مجموع الأماكن)
    min_quantity = Column(Qty(), nullable=False, default=0.0, server_default="0")  # حد أدنى للتنبيه
    # المنتجات ما بتتحذفش - بتتعطّل (is_active=False) فتختفي من القوايم والفواتير الجديدة وسجلها يفضل محفوظ
    is_active = Column(Boolean, nullable=False, default=True, server_default="1", index=True)
    # مفتاح صورة المنتج في مخزن الوسائط (services/media_store.py). NULL = مفيش صورة. بيتغيّر مع كل صورة جديدة (فالـ URL والكاش بيتحدّثوا لوحدهم)
    image_key = Column(String(32), nullable=True)
    created_at = Column(DateTime, default=now_cairo)
    updated_at = Column(DateTime, default=now_cairo, onupdate=now_cairo)

    category = relationship("Category", back_populates="products")
    brand = relationship("Brand", back_populates="products")
    stock_in_items = relationship("StockInItem", back_populates="product")
    stock_out_items = relationship("StockOutItem", back_populates="product")
    locations = relationship("ProductLocation", back_populates="product", cascade="all, delete-orphan")


class StockInInvoice(Base):
    """إذن إضافة (وارد) - ممكن يحتوي على أكتر من منتج. الحالات: completed / voided بس (مفيش held ولا حجز في الوارد)."""
    __tablename__ = "stock_in_invoices"
    __table_args__ = (CheckConstraint("status IN ('completed', 'voided')", name="status_valid"),)

    id = Column(Integer, primary_key=True, index=True)
    supplier_id = Column(Integer, ForeignKey("suppliers.id"), nullable=True)
    received_by_id = Column(Integer, ForeignKey("users.id"), nullable=True)  # مين استلم (ممكن يبقى NULL لو اتمسح)
    received_by_username = Column(String(50), nullable=True)  # نسخة من اسمه وقت التسجيل - بتفضل موجودة دايمًا
    date = Column(DateTime, default=now_cairo)
    notes = Column(Text, nullable=True)
    status = Column(String(20), nullable=False, default="completed", server_default="completed", index=True)
    # مفتاح منع التكرار (UUID من الواجهة): نفس المفتاح = نفس المستند (انظر services/idempotency)
    idempotency_key = Column(String(36), nullable=True)
    voided_at = Column(DateTime, nullable=True)
    voided_by_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    voided_by_username = Column(String(50), nullable=True)
    void_reason = Column(String(500), nullable=True)

    supplier = relationship("Supplier", back_populates="stock_in_invoices")
    received_by = relationship("User", foreign_keys=[received_by_id])
    voided_by = relationship("User", foreign_keys=[voided_by_id])
    items = relationship("StockInItem", back_populates="invoice", cascade="all, delete-orphan")


class StockInItem(Base):
    """سطر منتج داخل فاتورة وارد."""
    __tablename__ = "stock_in_items"

    id = Column(Integer, primary_key=True, index=True)
    invoice_id = Column(Integer, ForeignKey("stock_in_invoices.id"), nullable=False)
    product_id = Column(Integer, ForeignKey("products.id"), nullable=False)
    quantity = Column(Qty(), nullable=False)
    unit_price = Column(Money(), nullable=True)

    invoice = relationship("StockInInvoice", back_populates="items")
    product = relationship("Product", back_populates="stock_in_items")
    location_id = Column(Integer, ForeignKey("locations.id"), nullable=True)  # مكان التخزين اللي اتحط/اتسحب منه (اختياري)
    location = relationship("Location")


class StockOutInvoice(Base):
    """
    إذن صرف. الدورة: quote (عرض سعر: مفيش تأثير على المخزون) ← reserved (حجز: بيقلّل المتاح بس) ← completed (صرف فعلي)،
    ومسار جانبي voided (ملغاة، السجل بيفضل). رقم المستند = id.
    """
    __tablename__ = "stock_out_invoices"
    __table_args__ = (
        CheckConstraint("status IN ('quote', 'reserved', 'completed', 'voided')", name="status_valid"),
    )

    id = Column(Integer, primary_key=True, index=True)
    recipient_id = Column(Integer, ForeignKey("recipients.id"), nullable=True)
    delivered_by_id = Column(Integer, ForeignKey("users.id"), nullable=True)  # مين أنشأ/سلّم (ممكن يبقى NULL لو اتمسح)
    delivered_by_username = Column(String(50), nullable=True)  # نسخة من اسمه وقت التسجيل - بتفضل موجودة دايمًا
    # date = تاريخ المستند؛ بيتحدّث لوقت التنفيذ لما الحجز يتحوّل لـ completed (عشان التقارير وسجل الحركة يعكسوا الصرف الفعلي)
    date = Column(DateTime, default=now_cairo)
    created_at = Column(DateTime, default=now_cairo)
    completed_at = Column(DateTime, nullable=True)
    notes = Column(Text, nullable=True)

    status = Column(String(20), nullable=False, default="completed", server_default="completed", index=True)
    idempotency_key = Column(String(36), nullable=True)
    voided_at = Column(DateTime, nullable=True)
    voided_by_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    voided_by_username = Column(String(50), nullable=True)
    void_reason = Column(String(500), nullable=True)
    copied_from_id = Column(Integer, ForeignKey("stock_out_invoices.id"), nullable=True)  # "إلغاء وإعادة إنشاء": المستند الأصلي

    # خصم/ضريبة على إجمالي المستند (اختياريين): الخصم amount (مبلغ) أو percent (نسبة %)، والضريبة نسبة % فقط
    discount_type = Column(String(10), nullable=True)
    discount_value = Column(Numeric(14, 2, asdecimal=False), nullable=True)
    tax_type = Column(String(10), nullable=True)
    tax_value = Column(Numeric(14, 2, asdecimal=False), nullable=True)
    # الإجماليات المحسوبة وقت الحفظ: subtotal (قبل الخصم) - discount = صافي القيمة، + tax = grand_total
    subtotal_amount = Column(Numeric(14, 2, asdecimal=False), nullable=True)
    discount_amount = Column(Numeric(14, 2, asdecimal=False), nullable=True)
    tax_amount = Column(Numeric(14, 2, asdecimal=False), nullable=True)
    grand_total = Column(Numeric(14, 2, asdecimal=False), nullable=True)

    recipient = relationship("Recipient", back_populates="stock_out_invoices")
    delivered_by = relationship("User", foreign_keys=[delivered_by_id])
    voided_by = relationship("User", foreign_keys=[voided_by_id])
    items = relationship("StockOutItem", back_populates="invoice", cascade="all, delete-orphan")


class StockOutItem(Base):
    """سطر منتج داخل فاتورة صادر."""
    __tablename__ = "stock_out_items"

    id = Column(Integer, primary_key=True, index=True)
    invoice_id = Column(Integer, ForeignKey("stock_out_invoices.id"), nullable=False)
    product_id = Column(Integer, ForeignKey("products.id"), nullable=False)
    quantity = Column(Qty(), nullable=False)
    unit_price = Column(Money(), nullable=True)

    invoice = relationship("StockOutInvoice", back_populates="items")
    product = relationship("Product", back_populates="stock_out_items")
    location_id = Column(Integer, ForeignKey("locations.id"), nullable=True)  # مكان التخزين اللي اتحط/اتسحب منه (اختياري)
    location = relationship("Location")


class QuantityAdjustment(Base):
    """
    سجل لأي تعديل يدوي على كمية منتج (بره فواتير الوارد/الصادر العادية).
    مش بيظهر في الموقع - بس قابل للتحميل كملف Excel من تاب التقارير (للأدمن).
    """
    __tablename__ = "quantity_adjustments"

    id = Column(Integer, primary_key=True, index=True)
    product_id = Column(Integer, ForeignKey("products.id"), nullable=False)
    old_quantity = Column(Qty(), nullable=False)
    new_quantity = Column(Qty(), nullable=False)
    difference = Column(Qty(), nullable=False)
    changed_by_id = Column(Integer, ForeignKey("users.id"), nullable=True)  # ممكن يبقى NULL لو الحساب اتمسح
    changed_by_username = Column(String(50), nullable=True)  # نسخة من اسمه وقت التعديل
    reason = Column(Text, nullable=True)
    date = Column(DateTime, default=now_cairo)
    # تفاصيل إضافية لتسويات الجرد (بتبقى NULL للتعديلات اليدوية القديمة): سجل لكل (منتج + موقع) فيه فرق
    location_id = Column(Integer, ForeignKey("locations.id"), nullable=True)
    location_code = Column(String(255), nullable=True)  # نسخة من كود الموقع وقت التسوية
    stocktake_id = Column(Integer, ForeignKey("stocktakes.id"), nullable=True)
    unit_price = Column(Money(), nullable=True)  # سعر بيع المنتج وقت لقطة الجرد (مش تكلفة)
    value_difference = Column(Money(), nullable=True)  # الفرق × unit_price (بسعر البيع)

    product = relationship("Product")
    changed_by = relationship("User")



# =====================================================================
#  Dynamic Location Hierarchy
#  Warehouse -> Location -> Location -> ... (عدد مستويات مفتوح لكل مخزن)
#  الـ Full Location Code (زي W1-F3-R5-S2) بيتبني وقت العرض من الـ parents
#  ومش متخزن في أي جدول.
# =====================================================================
class Warehouse(Base):
    __tablename__ = "warehouses"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(100), nullable=False)
    code = Column(String(30), unique=True, index=True, nullable=False)  # الكود اللي المستخدم بيشوفه (بيتخزن Upper-case)
    # مكان الاستلام الافتراضي (اختياري): أي بضاعة بتدخل المخزن ده من فاتورة وارد بتتحط فيه تلقائيًا، وبعدين
    # الموظف بينقلها لمكانها النهائي (الرص). من غير FK عشان ما يبقاش فيه تبعية دائرية مع locations - الـ API هو اللي بيتحقق.
    default_location_id = Column(Integer, nullable=True)
    created_at = Column(DateTime, default=now_cairo)

    locations = relationship("Location", back_populates="warehouse")


class Location(Base):
    __tablename__ = "locations"
    # parent_key = COALESCE(parent_id, 0): عمود عادي NOT NULL بيتحدّث تلقائيًا (listener تحت) عشان الـ unique يمنع تكرار الكود
    # بين الإخوة حتى لما parent_id = NULL (في MySQL/SQLite الـ NULL مش بيتساوى بـ NULL فالـ unique القديم كان بيسمح بالتكرار)
    __table_args__ = (UniqueConstraint("warehouse_id", "parent_key", "code", name="uq_location_sibling_code"),)

    id = Column(Integer, primary_key=True, index=True)
    warehouse_id = Column(Integer, ForeignKey("warehouses.id"), nullable=False, index=True)
    parent_id = Column(Integer, ForeignKey("locations.id"), nullable=True, index=True)  # NULL = تحت المخزن مباشرة
    parent_key = Column(Integer, nullable=False, default=0, server_default="0")
    name = Column(String(100), nullable=False)
    code = Column(String(30), nullable=False)  # كود المستوى ده بس (مش الكود الكامل)
    type = Column(String(50), nullable=True)  # اختياري: دور / غرفة / رف ... (وصف فقط، النظام ما بيفترضش معنى له)
    created_at = Column(DateTime, default=now_cairo)

    warehouse = relationship("Warehouse", back_populates="locations")
    parent = relationship("Location", remote_side=[id], back_populates="children")
    children = relationship("Location", back_populates="parent")


class ProductLocation(Base):
    """كمية المنتج في مكان تخزين معيّن (المنتج الواحد ممكن يبقى في أكتر من مكان)."""
    __tablename__ = "product_locations"
    __table_args__ = (
        UniqueConstraint("product_id", "location_id", name="uq_product_location"),
        CheckConstraint("quantity >= 0", name="quantity_nonneg"),
        CheckConstraint("reserved >= 0", name="reserved_nonneg"),
        CheckConstraint("reserved <= quantity", name="reserved_within_qty"),  # الحجز عمره ما يتخطى الرصيد الفعلي
    )

    id = Column(Integer, primary_key=True, index=True)
    product_id = Column(Integer, ForeignKey("products.id"), nullable=False, index=True)
    location_id = Column(Integer, ForeignKey("locations.id"), nullable=False, index=True)
    quantity = Column(Qty(), nullable=False, default=0.0)  # on_hand: الرصيد الفعلي في المكان
    # الكمية المحجوزة في المكان ده لإذونات صرف حالتها reserved (مش بتنقص الرصيد الفعلي). available = quantity - reserved
    reserved = Column(Qty(), nullable=False, default=0.0, server_default="0")

    product = relationship("Product", back_populates="locations")
    location = relationship("Location")


class LocationTransfer(Base):
    """سجل نقل كمية منتج من مكان لمكان - حركة مستقلة بتظهر في سجل الحركات والتقارير."""
    __tablename__ = "location_transfers"

    id = Column(Integer, primary_key=True, index=True)
    product_id = Column(Integer, ForeignKey("products.id"), nullable=False, index=True)
    from_location_id = Column(Integer, ForeignKey("locations.id"), nullable=False)
    to_location_id = Column(Integer, ForeignKey("locations.id"), nullable=False)
    quantity = Column(Qty(), nullable=False)
    moved_by_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    moved_by_username = Column(String(50), nullable=True)  # نسخة من الاسم وقت النقل - بتفضل حتى لو الحساب اتمسح
    notes = Column(Text, nullable=True)
    date = Column(DateTime, default=now_cairo, index=True)

    product = relationship("Product")
    from_location = relationship("Location", foreign_keys=[from_location_id])
    to_location = relationship("Location", foreign_keys=[to_location_id])
    moved_by = relationship("User")


class LoginAttempt(Base):
    """محاولة دخول فاشلة - بتتخزن في القاعدة (مش في الذاكرة) عشان حماية التخمين تشتغل صح مع أكتر من worker
    وما تتصفّرش لما السيرفر يتعمله restart. بتتنضّف تلقائيًا بعد انتهاء فترة الحظر."""
    __tablename__ = "login_attempts"

    id = Column(Integer, primary_key=True, index=True)
    ip = Column(String(64), nullable=False, index=True)
    username = Column(String(64), nullable=False, index=True)  # lower-case
    attempted_at = Column(DateTime, nullable=False, index=True)  # UTC


class CompanySettings(Base):
    """بيانات الشركة (صف واحد بس id=1): الاسم + رقمين تليفون + اللوجو (بيتخزن في القاعدة نفسها)."""
    __tablename__ = "company_settings"

    id = Column(Integer, primary_key=True)
    name = Column(String(150), nullable=True)
    phone1 = Column(String(30), nullable=True)
    phone2 = Column(String(30), nullable=True)
    # LONGBLOB على MySQL (الـ BLOB العادي حده 64KB) و BLOB عادي على SQLite
    logo = Column(LargeBinary().with_variant(LONGBLOB(), "mysql"), nullable=True)
    logo_mime = Column(String(30), nullable=True)
    logo_etag = Column(String(64), nullable=True)  # SHA-1 للمحتوى: بيتستخدم كـ ETag وكرقم نسخة للكاش
    updated_at = Column(DateTime, default=now_cairo, onupdate=now_cairo)


class AuditLog(Base):
    """سجل تدقيق (بيتكتب جوه نفس الـ transaction بتاع العملية). user_id من غير FK عشان مسح مستخدم ما يتعارضش مع السجل."""
    __tablename__ = "audit_log"

    id = Column(Integer, primary_key=True, index=True)
    at = Column(DateTime, nullable=False, default=now_cairo, index=True)
    user_id = Column(Integer, nullable=True)
    username = Column(String(50), nullable=True)
    ip = Column(String(64), nullable=True)
    entity_type = Column(String(40), nullable=False)
    entity_id = Column(String(64), nullable=True)
    action = Column(String(40), nullable=False)
    summary = Column(Text, nullable=True)  # JSON مختصر (قبل/بعد) بالعربي

    __table_args__ = (Index("ix_audit_log_entity", "entity_type", "entity_id"),)


class AppSetting(Base):
    """إعدادات عامة key/value (PUBLIC_BASE_URL، وعلامة اكتمال الإعداد الأول)."""
    __tablename__ = "app_settings"

    key = Column(String(64), primary_key=True)
    value = Column(Text, nullable=True)
    updated_by_id = Column(Integer, nullable=True)
    updated_by_username = Column(String(50), nullable=True)
    updated_at = Column(DateTime, default=now_cairo, onupdate=now_cairo)


class Stocktake(Base):
    """جلسة جرد: draft ← counting ← review ← approved (أو cancelled). التسوية بتحصل وقت الاعتماد بس."""
    __tablename__ = "stocktakes"
    __table_args__ = (
        CheckConstraint("status IN ('draft', 'counting', 'review', 'approved', 'cancelled')", name="status_valid"),
    )

    id = Column(Integer, primary_key=True, index=True)
    warehouse_id = Column(Integer, ForeignKey("warehouses.id"), nullable=True)
    location_id = Column(Integer, ForeignKey("locations.id"), nullable=True)
    status = Column(String(20), nullable=False, default="draft", server_default="draft", index=True)
    note = Column(String(500), nullable=True)
    created_by_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    created_by_username = Column(String(50), nullable=True)
    created_at = Column(DateTime, default=now_cairo)
    approved_by_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    approved_by_username = Column(String(50), nullable=True)
    approved_at = Column(DateTime, nullable=True)
    cancel_reason = Column(String(300), nullable=True)  # سبب الإلغاء (اختياري)
    cancelled_by_username = Column(String(50), nullable=True)
    cancelled_at = Column(DateTime, nullable=True)

    lines = relationship("StocktakeLine", back_populates="stocktake", cascade="all, delete-orphan")


class StocktakeLine(Base):
    __tablename__ = "stocktake_lines"
    __table_args__ = (
        UniqueConstraint("stocktake_id", "product_id", "location_id", name="uq_stocktake_line"),
        CheckConstraint("system_qty >= 0", name="system_nonneg"),
        CheckConstraint("counted_qty IS NULL OR counted_qty >= 0", name="counted_nonneg"),
    )

    id = Column(Integer, primary_key=True, index=True)
    stocktake_id = Column(Integer, ForeignKey("stocktakes.id", ondelete="CASCADE"), nullable=False, index=True)
    product_id = Column(Integer, ForeignKey("products.id"), nullable=False, index=True)
    location_id = Column(Integer, ForeignKey("locations.id"), nullable=False)
    system_qty = Column(Qty(), nullable=False)  # snapshot وقت الإنشاء
    counted_qty = Column(Qty(), nullable=True)  # NULL = لسه ماتعدّش
    unit_price = Column(Money(), nullable=True)  # snapshot لسعر بيع المنتج (تقييم الفروقات)
    # --- وقت العد والمتوقع (migration 0005). كلهم NULL في الأسطر القديمة (اللي اتعملت قبل الـ migration) ---
    snapshot_seq = Column(Integer, nullable=True)  # آخر seq في سجل حركات (المنتج+المكان) وقت اللقطة. NULL = سطر قديم: لازم إعادة عد
    counted_at = Column(DateTime, nullable=True)  # وقت تسجيل العد في النظام (وقت الحفظ)
    declared_count_at = Column(DateTime, nullable=True)  # وقت العد الفعلي لو المستخدم أعلنه (Excel أو إدخال متأخر). لو موجود هو اللي بيتحسب منه الـ cutoff
    count_source = Column(String(10), nullable=True)  # app (وقت الحفظ) | declared (وقت معلن) | excel (استيراد من غير وقت = معلّق للمراجعة)
    cutoff_seq = Column(Integer, nullable=True)  # آخر حركة اتحسبت قبل العد. NULL = وقت العد مجهول
    expected_qty = Column(Qty(), nullable=True)  # المتوقع وقت العد = لقطة الجرد + الحركات لحد cutoff_seq
    approved_at = Column(DateTime, nullable=True)  # السطر اتسوّى (الاعتماد الجزئي): بعدها مبيتعدّلش
    final_qty = Column(Qty(), nullable=True)  # رصيد المكان بعد التسوية

    stocktake = relationship("Stocktake", back_populates="lines")
    product = relationship("Product")
    location = relationship("Location")


# فهارس أداء للتقارير والسجلات (التواريخ وأعمدة الربط بتتفلتر وتتجمّع عليها كتير) - كانت في migrations.py القديم
_EXTRA_INDEXES = [
    ("ix_stock_in_invoices_date", StockInInvoice.date),
    ("ix_stock_out_invoices_date", StockOutInvoice.date),
    ("ix_stock_in_invoices_supplier", StockInInvoice.supplier_id),
    ("ix_stock_out_invoices_recipient", StockOutInvoice.recipient_id),
    ("ix_stock_in_items_invoice", StockInItem.invoice_id),
    ("ix_stock_in_items_product", StockInItem.product_id),
    ("ix_stock_out_items_invoice", StockOutItem.invoice_id),
    ("ix_stock_out_items_product", StockOutItem.product_id),
    ("ix_quantity_adjustments_date", QuantityAdjustment.date),
    ("ix_quantity_adjustments_product", QuantityAdjustment.product_id),
    ("ix_quantity_adjustments_stocktake", QuantityAdjustment.stocktake_id),
    ("ix_login_logs_login_time", LoginLog.login_time),
    ("ix_login_logs_expires_at", LoginLog.expires_at),
]
_UNIQUE_INDEXES = [
    ("uq_stock_in_invoices_idem", StockInInvoice.idempotency_key),
    ("uq_stock_out_invoices_idem", StockOutInvoice.idempotency_key),
]
for _name, _col in _UNIQUE_INDEXES:
    Index(_name, _col, unique=True)
for _name, _col in _EXTRA_INDEXES:
    Index(_name, _col)



class ImageBatch(Base):
    """
    حالة دورة حياة دفعة رفع صور المنتجات. الصور وقايمة العناصر نفسها في staging/<token>/meta.json على مخزن الوسائط؛
    الجدول ده هو المرجع الوحيد لمين "ماسك" الدفعة دلوقتي، وانتقالات حالته ذرّية (UPDATE ... WHERE status=...) فمفيش طلبين يطبّقوا نفس الدفعة.
    - status: pending -> applying -> applied | discarded (applying بيتسترجع بعد انتهاء الـ lease لو الـ process وقع).
    - generation: بيزيد مع كل استحواذ على الدفعة (fencing token): أي طلب قديم بيكمل بعد ما غيره استحوذ بيتوقف.
    - lease_expires_at: UTC (مش توقيت القاهرة، عشان تغيير التوقيت الصيفي ما يأثرش على الـ lease).
    """
    __tablename__ = "image_batches"

    token = Column(String(32), primary_key=True)
    user_id = Column(Integer, nullable=False)
    status = Column(String(16), nullable=False, default="pending")
    generation = Column(Integer, nullable=False, default=0)
    lease_expires_at = Column(DateTime, nullable=True)
    replace_existing = Column(Boolean, nullable=False, default=False)
    result_json = Column(Text, nullable=True)
    created_at = Column(DateTime, default=now_cairo)
    updated_at = Column(DateTime, default=now_cairo, onupdate=now_cairo)

    __table_args__ = (CheckConstraint("status IN ('pending', 'applying', 'applied', 'discarded')", name="status_valid"),)



class StockCursor(Base):
    """
    عدّاد حركات لكل (منتج + مكان). بيتزوّد في **نفس الـ transaction** بتاعة تغيير الرصيد، وبيمسك قفل على صفه لحد الـ commit:
    معاملتين على نفس (منتج + مكان) بيتسلسلوا، فترتيب seq هو ترتيب الـ commit بالظبط (عكس auto-increment اللي بيتحجز قبل الـ commit).
    الصف عمره ما بيتمسح (على عكس product_locations اللي بيتشال لما الرصيد يوصل صفر). مفيش FK عن قصد: ده سجل تاريخي ومينفعش يمنع حذف موقع.
    """
    __tablename__ = "stock_cursors"

    product_id = Column(Integer, primary_key=True, autoincrement=False)
    location_id = Column(Integer, primary_key=True, autoincrement=False)
    seq = Column(Integer, nullable=False, default=0)


class StockMovement(Base):
    """
    سجل حركات المخزون (ledger): كل تغيير في الرصيد الفعلي لمكان = صف واحد (delta موجب = وارد، سالب = صادر). الحجز وفكه مش حركات (مبيغيّروش الفعلي).
    بيتكتب من inventory.py بس، في نفس الـ transaction بتاعة تحديث الرصيد: مفيش رصيد اتغيّر من غير حركة ولا حركة من غير رصيد.
    مجموع delta لـ (منتج + مكان) من أول الـ ledger = الرصيد، وseq متصل 1..n.
    """
    __tablename__ = "stock_movements"
    __table_args__ = (
        UniqueConstraint("product_id", "location_id", "seq", name="uq_stock_movement_seq"),
        CheckConstraint("delta <> 0", name="delta_nonzero"),
    )

    id = Column(Integer, primary_key=True)
    product_id = Column(Integer, nullable=False)
    location_id = Column(Integer, nullable=False)
    seq = Column(Integer, nullable=False)
    delta = Column(Qty(), nullable=False)
    kind = Column(String(20), nullable=False)  # in | out | transfer_in | transfer_out | adjust | stocktake
    ref = Column(String(40), nullable=True)  # المستند/العملية اللي سبّبت الحركة، مثلًا stock_in:12 أو stock_out:7 أو stocktake:5
    created_at = Column(DateTime, nullable=False, default=now_cairo)


@event.listens_for(Location, "before_insert")
@event.listens_for(Location, "before_update")
def _sync_location_parent_key(mapper, connection, target):
    target.parent_key = target.parent_id or 0
