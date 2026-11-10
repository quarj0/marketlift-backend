import strawberry
from strawberry.scalars import JSON


@strawberry.type
class PlatformConfigurationType:
    marketplace_name: str
    support_email: str
    allow_new_registrations: bool
    allow_seller_activation: bool
    maintenance_mode: bool
    automated_listing_flagging: bool
    seller_verification_required: bool
    default_listing_duration_days: int
    min_listing_images: int
    max_listing_images: int
    high_risk_threshold: int
    admin_email_operational_alerts: bool
    admin_verification_queue_alerts: bool
    admin_payment_failure_alerts: bool
    feature_flags: JSON


@strawberry.input
class PlatformConfigurationInput:
    marketplace_name: str | None = None
    support_email: str | None = None
    allow_new_registrations: bool | None = None
    allow_seller_activation: bool | None = None
    maintenance_mode: bool | None = None
    automated_listing_flagging: bool | None = None
    seller_verification_required: bool | None = None
    default_listing_duration_days: int | None = None
    min_listing_images: int | None = None
    max_listing_images: int | None = None
    high_risk_threshold: int | None = None
    admin_email_operational_alerts: bool | None = None
    admin_verification_queue_alerts: bool | None = None
    admin_payment_failure_alerts: bool | None = None
    feature_flags: JSON | None = None


@strawberry.type
class MarketType:
    code: str
    country_name: str
    locale: str
    currency: str
    currency_symbol: str
    timezone: str
    payment_provider: str
    payment_methods: list[str]
    identity_provider: str
    identity_label: str
    identity_key: str
    location_mode: str
    is_enabled: bool
    is_default: bool
    sort_order: int
    pricing_ready: bool
    pricing_issues: list[str]
    payment_ready: bool
    payment_readiness_message: str
    identity_ready: bool
    identity_readiness_message: str
    launch_ready: bool
    launch_issues: list[str]


@strawberry.input
class MarketConfigurationInput:
    is_enabled: bool | None = None
    is_default: bool | None = None
    payment_provider: str | None = None
    payment_methods: list[str] | None = None
    identity_provider: str | None = None
    sort_order: int | None = None


@strawberry.type
class SellerPlanMarketPriceType:
    market_code: str
    currency: str
    plan_id: str
    plan_name: str
    monthly_price: float
    yearly_price: float
    active: bool


@strawberry.type
class PromotionMarketPriceType:
    market_code: str
    currency: str
    promotion_id: str
    promotion_name: str
    price: float
    active: bool


@strawberry.type
class AfricaPlanPricePresetType:
    plan_id: str
    monthly_price: float
    yearly_price: float


@strawberry.type
class AfricaPromotionPricePresetType:
    promotion_id: str
    price: float


@strawberry.type
class AfricaMarketPricePresetType:
    market_code: str
    currency: str
    plans: list[AfricaPlanPricePresetType]
    promotions: list[AfricaPromotionPricePresetType]


@strawberry.type
class AfricaPricePresetApplicationType:
    market_code: str
    currency: str
    created: int
    updated: int
    preserved: int
    pricing_ready: bool
    pricing_issues: list[str]


@strawberry.type
class ProductionReadinessItemType:
    key: str
    label: str
    category: str
    status: str
    required: bool
    message: str
    hint: str


@strawberry.type
class ProductionReadinessType:
    ready: bool
    blockers: int
    warnings: int
    checked_at: str
    items: list[ProductionReadinessItemType]
