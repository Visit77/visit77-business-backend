from booking.room_beds import snapshot_bed_type
from booking.room_views import snapshot_room_views
from booking.hotel_policies import public_hotel_policies
from datetime import timedelta, timezone as datetime_timezone
from decimal import Decimal, InvalidOperation
from urllib.parse import urlsplit
import json
import re

from django.db.models import Q
from django.utils import timezone
from rest_framework import serializers

from booking.room_pricing import extra_bed_price_is_set_up, effective_room_amounts, seasonal_price_metadata, extra_bed_price_payload, extra_bed_amounts, discounted_room_amounts, guest_price_fields, market_default_prices, room_price_today
from booking.add_on_templates import normalize_configuration_schema
from booking.models import (
    AddOn,
    AddOnTemplate,
    AddOnTemplateRequest,
    Booking,
    BookingAddOn,
    BookingRoom,
    BookingRoomNight,
    DailyInventory,
    DailyRate,
    Guest,
    GuestIdentityDocument,
    Hotel,
    Invoice,
    OTAInvoiceCharge,
    OTAInventoryClosure,
    PMSInvoiceCharge,
    InvoiceLine,
    MealPlan,
    Payment,
    PhysicalRoom,
    PhysicalRoomActionHistory,
    PhysicalRoomBlock,
    RatePlan,
    RatePeriod,
    RoomAssignment,
    RoomType,
    RoomTypeMealPlan,
)


_CHARGE_SNAPSHOT_MONEY_KEYS = {
    "value", "amount", "calculation_base", "manual_charge_total",
    "discount_amount", "adjustment_amount", "manual_tax_total",
    "total_additional_charges", "previous_balance",
}


def decimalize_charge_snapshot(value, key=None):
    """Expose monetary snapshot values as decimals while keeping JSON storage stable."""
    if isinstance(value, dict):
        return {
            item_key: decimalize_charge_snapshot(item, item_key)
            for item_key, item in value.items()
        }
    if isinstance(value, list):
        return [decimalize_charge_snapshot(item, key) for item in value]
    if key not in _CHARGE_SNAPSHOT_MONEY_KEYS or value is None:
        return value
    try:
        return Decimal(str(value)).quantize(Decimal("0.01"))
    except (InvalidOperation, TypeError, ValueError):
        return value


CANCELLATION_POLICY_NAMES = {
    "non_refundable": "Non-Refundable",
    "full_refund": "Fully Refund",
    "partial_refund": "Partial Refund",
}

DEFAULT_CANCELLATION_POLICY = {
    "type": "non_refundable",
    "name": "Non-Refundable",
}


def _latest_receipt_payment(booking):
    if not booking:
        return None
    payments = [payment for payment in booking.payments.all()
                if payment.receipt_number and payment.status != Payment.Status.REVERSED]
    if not payments:
        return None
    return max(
        payments,
        key=lambda item: (item.paid_at or item.created_at, item.created_at, str(item.id)),
    )


def booking_invoice_url(booking):
    payment = _latest_receipt_payment(booking)
    if not payment or not payment.invoice_id:
        return None
    return (
        f"/api/v1/public/bookings/{booking.public_token}/"
        f"invoices/{payment.invoice_id}/pdf/"
    )


def booking_receipt_url(booking):
    payment = _latest_receipt_payment(booking)
    if not payment:
        return None
    return (
        f"/api/v1/public/bookings/{booking.public_token}/"
        f"receipts/{payment.id}/pdf/"
    )


def normalize_cancellation_policy(config):
    if not isinstance(config, dict):
        return config
    normalized = dict(config)
    if normalized.get("type") == "free_full_refund":
        normalized["type"] = "full_refund"
    name = CANCELLATION_POLICY_NAMES.get(normalized.get("type"))
    if name:
        normalized["name"] = name
    return normalized


def validate_request_business_scope(serializer, attrs):
    request = serializer.context.get("request")
    core_business_id = getattr(request, "booking_core_business_id", None) if request else None
    if not core_business_id:
        return
    candidate = attrs.get("hotel") or attrs.get("room_type") or attrs.get("rate_plan")
    if candidate is None and serializer.instance is not None:
        candidate = serializer.instance
    hotel = getattr(candidate, "hotel", None)
    if hotel is None and hasattr(candidate, "room_type"):
        hotel = candidate.room_type.hotel
    if hotel is None and hasattr(candidate, "rate_plan"):
        hotel = candidate.rate_plan.room_type.hotel
    if hotel is not None and hotel.core_business_id != core_business_id:
        raise serializers.ValidationError("This object does not belong to the requested business scope.")


class InvoiceChargeSerializerBase(serializers.ModelSerializer):
    hotel = serializers.PrimaryKeyRelatedField(read_only=True)

    def validate_title(self, value):
        title = value.strip()
        if not title:
            raise serializers.ValidationError("Name cannot be blank.")
        return title

    def validate(self, attrs):
        instance = self.instance
        charge_type = attrs.get("charge_type", getattr(instance, "charge_type", None))
        charge_kind = attrs.get("charge_kind", getattr(instance, "charge_kind", None))
        mode = attrs.get("mode", getattr(instance, "mode", None))
        value = attrs.get("value", getattr(instance, "value", Decimal("0")))
        if mode in {"percentage", "fixed"} and "value" not in attrs and instance is None:
            raise serializers.ValidationError({"value": "Required for percentage or fixed charges."})
        if mode == "percentage" and value > 100:
            raise serializers.ValidationError({"value": "Percentage cannot exceed 100."})
        if charge_type == "service" and mode == "do_not_show":
            raise serializers.ValidationError({"mode": "Service charges cannot use do_not_show mode."})
        allowed_kinds = {
            "tax": {"tax", "other_tax"},
            "service": {"service_charge", "other_charge"},
        }
        if charge_type and charge_kind not in allowed_kinds.get(charge_type, set()):
            raise serializers.ValidationError({
                "charge_kind": f"Invalid charge kind for {charge_type} charges."
            })
        if mode in {"included", "do_not_show"}:
            attrs["value"] = Decimal("0")
        return attrs


class OTAInvoiceChargeSerializer(InvoiceChargeSerializerBase):
    class Meta:
        model = OTAInvoiceCharge
        fields = "__all__"
        read_only_fields = ["hotel", "created_at", "updated_at"]


class PMSInvoiceChargeSerializer(InvoiceChargeSerializerBase):
    class Meta:
        model = PMSInvoiceCharge
        fields = "__all__"
        read_only_fields = ["hotel", "created_at", "updated_at"]


class HotelSerializer(serializers.ModelSerializer):
    direct_booking_package = serializers.CharField(source="package", read_only=True)

    def get_fields(self):
        fields = super().get_fields()
        fields.pop("package", None)
        return fields

    class Meta:
        model = Hotel
        fields = "__all__"
        read_only_fields = [
            "core_business_id", "name", "slug", "address", "phone", "cover_image_url",
            "features", "core_snapshot", "access_snapshot", "synced_at",
            "ota_invoice_charges", "pms_invoice_charges", "document_code",
            "inventory_mode",
        ]

    def validate_base_currency(self, value):
        value = value.upper()
        if value not in {"MMK", "USD"}:
            raise serializers.ValidationError("Supported base currencies are MMK and USD.")
        return value


class PublicHotelSerializer(serializers.ModelSerializer):
    hotel_policies = serializers.SerializerMethodField()

    def get_hotel_policies(self, obj):
        return public_hotel_policies(obj)

    direct_booking_package = serializers.CharField(source="package", read_only=True)
    latitude = serializers.SerializerMethodField()
    longitude = serializers.SerializerMethodField()

    @staticmethod
    def get_latitude(obj):
        return (obj.core_snapshot or {}).get("latitude")

    @staticmethod
    def get_longitude(obj):
        return (obj.core_snapshot or {}).get("longitude")

    class Meta:
        model = Hotel
        fields = [
            "core_business_id",
            "name",
            "slug",
            "address",
            "phone",
            "cover_image_url",
            "latitude",
            "longitude",
            "base_currency",
            "direct_booking_package",
            "hotel_policies",
            "check_in_time",
            "check_out_time",
        ]


class AvailabilitySearchQuerySerializer(serializers.Serializer):
    check_in = serializers.DateField()
    check_out = serializers.DateField()
    adults = serializers.IntegerField(min_value=1, max_value=100, default=1)
    children = serializers.IntegerField(min_value=0, max_value=100, default=0)
    guest_market = serializers.ChoiceField(
        choices=[RatePlan.GuestMarket.LOCAL, RatePlan.GuestMarket.FOREIGN],
        default=RatePlan.GuestMarket.LOCAL,
    )
    display_currency = serializers.ChoiceField(choices=["MMK", "USD"], required=False)
    q = serializers.CharField(required=False, allow_blank=True, max_length=255, trim_whitespace=True)
    page = serializers.IntegerField(min_value=1, default=1)
    page_size = serializers.IntegerField(min_value=1, max_value=50, default=20)

    def validate(self, attrs):
        if attrs["check_out"] <= attrs["check_in"]:
            raise serializers.ValidationError({"check_out": "Must be after check_in."})
        return attrs


class BulkHotelAvailabilityQuerySerializer(serializers.Serializer):
    business_ids = serializers.ListField(
        child=serializers.IntegerField(min_value=1),
        allow_empty=False,
        max_length=5000,
    )
    check_in = serializers.DateField()
    check_out = serializers.DateField()
    adults = serializers.IntegerField(min_value=1, max_value=100, default=1)
    children = serializers.IntegerField(min_value=0, max_value=100, default=0)
    guest_market = serializers.ChoiceField(
        choices=[RatePlan.GuestMarket.LOCAL, RatePlan.GuestMarket.FOREIGN],
        default=RatePlan.GuestMarket.LOCAL,
    )

    def validate(self, attrs):
        if attrs["check_out"] <= attrs["check_in"]:
            raise serializers.ValidationError({"check_out": "Must be after check_in."})
        if (attrs["check_out"] - attrs["check_in"]).days > 90:
            raise serializers.ValidationError({"check_out": "A stay cannot exceed 90 nights."})
        attrs["business_ids"] = list(dict.fromkeys(attrs["business_ids"]))
        return attrs


class OTAHotelIdsQuerySerializer(serializers.Serializer):
    business_ids = serializers.ListField(
        child=serializers.IntegerField(min_value=1),
        allow_empty=False,
        max_length=5000,
    )

    def validate_business_ids(self, value):
        return list(dict.fromkeys(value))


class PublicOTARoomTypeCatalogQuerySerializer(serializers.Serializer):
    guest_market = serializers.ChoiceField(
        choices=[RatePlan.GuestMarket.LOCAL, RatePlan.GuestMarket.FOREIGN],
        required=False,
    )
    display_currency = serializers.ChoiceField(choices=["MMK", "USD"], required=False)


class OTARoomSaleStatusSerializer(serializers.Serializer):
    action = serializers.ChoiceField(choices=["open", "close"])
    note = serializers.CharField(required=False, allow_blank=True, max_length=500)


class OTARoomTimelineQuerySerializer(serializers.Serializer):
    timeline_status = serializers.ChoiceField(
        choices=["all", "active_today", "upcoming", "past"],
        default="all",
    )
    include_unselected = serializers.BooleanField(default=False)


class PublicOTARoomTypeCatalogSerializer(serializers.ModelSerializer):
    hotel_policies = serializers.SerializerMethodField()

    def get_hotel_policies(self, obj):
        return public_hotel_policies(obj.hotel)

    room_type_id = serializers.IntegerField(source="id", read_only=True)
    photos = serializers.SerializerMethodField()
    amenities = serializers.SerializerMethodField()
    facilities = serializers.SerializerMethodField()
    policies = serializers.SerializerMethodField()
    bed_type = serializers.SerializerMethodField()
    beds = serializers.SerializerMethodField()
    room_standard = serializers.SerializerMethodField()
    room_build_type = serializers.SerializerMethodField()
    room_view = serializers.SerializerMethodField()
    room_views = serializers.SerializerMethodField()
    room_area = serializers.SerializerMethodField()
    room_area_from = serializers.SerializerMethodField()
    room_area_to = serializers.SerializerMethodField()
    area_unit = serializers.SerializerMethodField()
    size_sqft = serializers.SerializerMethodField()
    default_prices = serializers.SerializerMethodField()
    default_price = serializers.SerializerMethodField()
    rate_plans = serializers.SerializerMethodField()
    breakfast = serializers.SerializerMethodField()
    meal_plans = serializers.SerializerMethodField()
    ota_enabled_room_count = serializers.IntegerField(read_only=True)
    ota_open_room_count = serializers.IntegerField(read_only=True, default=0)
    ota_enabled = serializers.SerializerMethodField()
    ota_available = serializers.SerializerMethodField()
    availability_calculated = serializers.SerializerMethodField()
    hotel_cancellation_policy = serializers.SerializerMethodField()
    room_cancellation_policy = serializers.SerializerMethodField()
    cancellation_policy = serializers.SerializerMethodField()

    def _snapshot_value(self, obj, key, default=None):
        return (obj.core_snapshot or {}).get(key, default)

    def get_photos(self, obj):
        return self._snapshot_value(obj, "photos", []) or []

    def get_amenities(self, obj):
        return self._snapshot_value(obj, "amenities", []) or []

    def get_facilities(self, obj):
        return self._snapshot_value(obj, "facilities", []) or []

    def get_policies(self, obj):
        return self._snapshot_value(obj, "policies", []) or []

    def get_hotel_cancellation_policy(self, obj):
        policy = (obj.hotel.core_snapshot or {}).get("hotel_cancellation_policy") or self._snapshot_value(
            obj, "hotel_cancellation_policy"
        )
        if policy:
            return policy
        snapshot = obj.core_snapshot or {}
        if not snapshot.get("room_cancellation_policy"):
            plans = self._plans(obj)
            default_plan = next((plan for plan in plans if plan.is_default), None)
            default_plan = default_plan or next(iter(plans), None)
            return default_plan.cancellation_policy if default_plan else None
        return None

    def get_room_cancellation_policy(self, obj):
        snapshot = obj.core_snapshot or {}
        return snapshot.get("room_cancellation_policy")

    def get_cancellation_policy(self, obj):
        snapshot = obj.core_snapshot or {}
        policy = (
            snapshot.get("effective_cancellation_policy")
            or snapshot.get("cancellation_policy")
            or self.get_hotel_cancellation_policy(obj)
        )
        if policy:
            return policy
        plans = self._plans(obj)
        default_plan = next((plan for plan in plans if plan.is_default), None)
        default_plan = default_plan or next(iter(plans), None)
        return default_plan.cancellation_policy if default_plan else None

    def get_bed_type(self, obj):
        return snapshot_bed_type(obj.core_snapshot)

    def get_beds(self, obj):
        return self._snapshot_value(obj, "beds", []) or []

    def get_room_standard(self, obj):
        return self._snapshot_value(obj, "room_standard")

    def get_room_build_type(self, obj):
        return self._snapshot_value(obj, "room_build_type")

    def get_room_view(self, obj):
        views = self.get_room_views(obj)
        return views[0] if views else None

    def get_room_views(self, obj):
        return snapshot_room_views(obj.core_snapshot)

    def get_room_area(self, obj):
        return self._snapshot_value(obj, "room_area")

    def get_room_area_from(self, obj):
        return self._snapshot_value(obj, "room_area_from")

    def get_room_area_to(self, obj):
        return self._snapshot_value(obj, "room_area_to")

    def get_area_unit(self, obj):
        return self._snapshot_value(obj, "area_unit")

    def get_size_sqft(self, obj):
        return self._snapshot_value(obj, "size_sqft")

    def get_default_prices(self, obj):
        prices = market_default_prices(obj, room_price_today(obj), list(obj.price_discounts.all()))
        plans = self._plans(obj, filter_market=False)
        for market, existing in prices.items():
            candidates = [plan for plan in plans if plan.guest_market == market]
            if not candidates:
                candidates = [plan for plan in plans if plan.guest_market == RatePlan.GuestMarket.ALL]
            if not candidates:
                candidates = list(obj.rate_plans.filter(guest_market=market).order_by("-is_default", "id"))
            if candidates:
                plan = next((plan for plan in candidates if plan.is_default), candidates[0])
                prices[market] = {**self._plan_payload(obj, plan, market=market), **existing}
            else:
                display_currency = self.context.get("display_currency") or obj.hotel.base_currency
                extra = extra_bed_price_payload(obj, market, display_currency)
                prices[market] = {
                    **existing,
                    "id": None, "code": None, "name": None,
                    "guest_market": market, "is_default": False,
                    "display_price": (
                        existing["usd_display_price"]
                        if display_currency == "USD" and existing["usd_display_price"] is not None
                        else existing["base_price"]
                    ),
                    "display_currency": display_currency,
                    "extra_bed_price_set_up": extra_bed_price_is_set_up(obj, market),
                    "extra_bed_base_price": extra["base_price"],
                    "extra_bed_base_currency": extra["base_currency"],
                    "extra_bed_usd_display_price": extra["usd_display_price"],
                    "extra_bed_display_price": extra["display_price"],
                    "extra_bed_display_currency": extra["display_currency"],
                    "extra_bed_price": extra,
                    "breakfast_included": None, "refundable": None, "cancellation_policy": None,
                }
        return prices

    def _plans(self, obj, filter_market=True):
        plans = getattr(obj, "ota_catalog_rate_plans", None)
        if plans is None:
            plans = list(obj.rate_plans.filter(is_active=True).order_by("guest_market", "code", "id"))
        guest_market = self.context.get("guest_market")
        if guest_market and filter_market:
            plans = [
                plan for plan in plans
                if plan.guest_market in [guest_market, RatePlan.GuestMarket.ALL]
            ]
        return plans

    def _plan_payload(self, obj, plan, market=None):
        display_currency = self.context.get("display_currency") or obj.hotel.base_currency
        price_date = room_price_today(obj)
        market = market or self.context.get("guest_market") or (
            plan.guest_market if plan.guest_market != RatePlan.GuestMarket.ALL else RatePlan.GuestMarket.LOCAL
        )
        original_base, original_usd, base_price, usd_price = effective_room_amounts(
            obj, plan.base_price, plan.usd_display_price,
            list(obj.price_discounts.all()) if obj.room_price_setup else [],
            price_date, market, obj.hotel.base_currency,
        )
        display_price = usd_price if display_currency == "USD" and usd_price is not None else base_price
        promo = guest_price_fields(original_base, base_price)
        extra_payload = extra_bed_price_payload(obj, market, display_currency)
        extra_base, extra_usd = extra_bed_amounts(obj, market)
        return {
            **promo,
            **{f"usd_{field}": value for field, value in guest_price_fields(
                original_usd, usd_price,
            ).items()},
            "price_date": str(price_date),
            **seasonal_price_metadata(obj, price_date, market),
            "id": plan.id,
            "code": plan.code,
            "name": plan.name,
            "guest_market": plan.guest_market,
            "is_default": plan.is_default,
            "base_price": base_price,
            "base_currency": obj.hotel.base_currency,
            "usd_display_price": usd_price,
            "display_price": display_price,
            "display_currency": display_currency,
            "extra_bed_price_set_up": extra_bed_price_is_set_up(obj, market),
            "extra_bed_base_price": extra_base,
            "extra_bed_base_currency": "MMK",
            "extra_bed_usd_display_price": extra_usd,
            "extra_bed_display_price": extra_payload["display_price"],
            "extra_bed_display_currency": extra_payload["display_currency"],
            "extra_bed_price": extra_payload,
            "breakfast_included": plan.breakfast_included,
            "refundable": plan.refundable,
            "cancellation_policy": plan.cancellation_policy,
        }

    def get_rate_plans(self, obj):
        return [self._plan_payload(obj, plan) for plan in self._plans(obj)]

    def get_default_price(self, obj):
        plans = self._plans(obj)
        if not plans:
            return None
        plan = next((item for item in plans if item.is_default), plans[0])
        payload = self._plan_payload(obj, plan)
        return {
            **{field: payload[field] for field in (
                "has_discount", "original_price", "discount_percentage", "discount_price", "price_date",
                "usd_has_discount", "usd_original_price", "usd_discount_percentage", "usd_discount_price",
                "is_seasonal", "seasonal_rate_id", "seasonal_rate_name",
            )},
            "rate_plan_id": payload["id"],
            "guest_market": payload["guest_market"],
            "base_price": payload["base_price"],
            "base_currency": payload["base_currency"],
            "usd_display_price": payload["usd_display_price"],
            "display_price": payload["display_price"],
            "display_currency": payload["display_currency"],
        }

    def get_breakfast(self, obj):
        return RoomTypeSerializer(context=self.context).get_breakfast(obj)

    def get_meal_plans(self, obj):
        plans = self.context.get("hotel_meal_plans")
        if plans is None:
            plans = obj.hotel.meal_plans.filter(core_active=True).order_by("name", "id")
        return MealPlanSerializer(plans, many=True).data

    def get_availability_calculated(self, obj):
        return False

    def get_ota_available(self, obj):
        return (
            obj.hotel.package in [Hotel.Package.OTA, Hotel.Package.OTA_PMS]
            and int(getattr(obj, "ota_open_room_count", 0) or 0) > 0
        )

    def get_ota_enabled(self, obj):
        return (
            obj.hotel.package in [Hotel.Package.OTA, Hotel.Package.OTA_PMS]
            and int(getattr(obj, "ota_enabled_room_count", 0) or 0) > 0
        )

    class Meta:
        model = RoomType
        fields = [
            "room_type_id", "core_room_type_id", "name", "description", "cover_image_url",
            "photos", "amenities", "facilities", "policies", "hotel_policies", "bed_type", "beds",
            "room_standard", "room_build_type", "room_view", "room_views", "room_area", "room_area_from",
            "room_area_to", "area_unit", "size_sqft", "max_adults", "max_children",
            "max_occupancy", "default_prices", "default_price", "rate_plans", "breakfast",
            "meal_plans", "ota_enabled_room_count", "ota_open_room_count", "ota_enabled", "ota_available",
            "availability_calculated",
            "hotel_cancellation_policy", "room_cancellation_policy", "cancellation_policy",
        ]


class RoomBoardQuerySerializer(serializers.Serializer):
    core_business_id = serializers.IntegerField(min_value=1, required=False)
    date = serializers.DateField(required=False)
    building_id = serializers.IntegerField(min_value=1, required=False)
    floor_id = serializers.IntegerField(min_value=1, required=False)
    building = serializers.CharField(required=False, allow_blank=True, max_length=120)
    floor = serializers.CharField(required=False, allow_blank=True, max_length=50)


class RoomTypeSerializer(serializers.ModelSerializer):
    upcoming_rates = serializers.SerializerMethodField()

    def get_upcoming_rates(self, obj):
        from booking.room_pricing_serializers import RoomUpcomingRateSerializer
        return RoomUpcomingRateSerializer(
            [row for row in obj.upcoming_rates.all() if row.applied_at is None], many=True,
        ).data

    def to_representation(self, instance):
        from booking.room_pricing import apply_due_upcoming_rates
        if apply_due_upcoming_rates(instance.id):
            instance.refresh_from_db()
        return super().to_representation(instance)

    extra_bed_price_set_up = serializers.BooleanField(read_only=True)
    local_base_price = serializers.DecimalField(source='local_mmk_price', max_digits=14, decimal_places=2, read_only=True, allow_null=True)
    foreign_base_price = serializers.DecimalField(source='foreign_mmk_price', max_digits=14, decimal_places=2, read_only=True, allow_null=True)
    extra_bed_local_base_price = serializers.DecimalField(source="extra_bed_local_mmk_price", max_digits=14, decimal_places=2, read_only=True, allow_null=True)
    extra_bed_foreign_base_price = serializers.DecimalField(source="extra_bed_foreign_mmk_price", max_digits=14, decimal_places=2, read_only=True, allow_null=True)
    base_currency = serializers.CharField(source='hotel.base_currency', read_only=True)

    seasonal_rates = serializers.SerializerMethodField()

    def get_seasonal_rates(self, obj):
        from booking.room_pricing_serializers import RoomSeasonalRateSerializer
        rows = [rate for rate in obj.seasonal_rates.all() if rate.ended_at is None and rate.end_date >= room_price_today(obj)]
        return RoomSeasonalRateSerializer(rows, many=True).data

    discounts = serializers.SerializerMethodField()

    def get_discounts(self, obj):
        from booking.room_pricing import visible_room_discounts
        from booking.room_pricing_serializers import RoomPriceDiscountSerializer
        return RoomPriceDiscountSerializer(
            visible_room_discounts(obj), many=True, context={"room_type": obj},
        ).data

    core_business_id = serializers.IntegerField(source="hotel.core_business_id", read_only=True)
    meal_plans = serializers.SerializerMethodField()
    breakfast = serializers.SerializerMethodField()
    rooms = serializers.SerializerMethodField()
    total_room_count = serializers.SerializerMethodField()
    ota_enabled_room_count = serializers.SerializerMethodField()

    def get_meal_plans(self, obj):
        links = obj.meal_plan_links.select_related("meal_plan").all()
        return RoomTypeMealPlanSerializer(links, many=True).data

    def get_breakfast(self, obj):
        selectable = obj.breakfast_plan_type in {
            RoomType.BreakfastPlanType.HOTEL_DEFAULT_PRICE,
            RoomType.BreakfastPlanType.CUSTOM_PRICE,
        }
        plan = obj.hotel.meal_plans.filter(
            is_default_for_room_type_breakfast=True,
            core_active=True,
        ).first() if selectable else None
        price = None
        if obj.breakfast_plan_type == RoomType.BreakfastPlanType.HOTEL_DEFAULT_PRICE and plan:
            price = {
                "local_base_price": plan.local_base_price,
                "local_usd_display_price": plan.local_usd_display_price,
                "foreign_base_price": plan.foreign_base_price,
                "foreign_usd_display_price": plan.foreign_usd_display_price,
            }
        elif obj.breakfast_plan_type == RoomType.BreakfastPlanType.CUSTOM_PRICE:
            price = {
                "local_base_price": obj.breakfast_custom_local_base_price,
                "local_usd_display_price": obj.breakfast_custom_local_usd_display_price,
                "foreign_base_price": obj.breakfast_custom_foreign_base_price,
                "foreign_usd_display_price": obj.breakfast_custom_foreign_usd_display_price,
            }
        return {
            "type": obj.breakfast_plan_type,
            "included": obj.breakfast_plan_type == RoomType.BreakfastPlanType.INCLUDED_IN_ROOM_PRICE,
            "selectable": selectable,
            "meal_plan": MealPlanSerializer(plan).data if plan else None,
            "price": price,
        }

    @staticmethod
    def _rooms(obj):
        prefetched = getattr(obj, "room_type_room_list", None)
        if prefetched is not None:
            return prefetched
        return list(obj.physical_rooms.filter(is_active=True).order_by(
            "building", "floor", "room_number", "id",
        ))

    def get_rooms(self, obj):
        if obj.hotel.inventory_mode == Hotel.InventoryMode.ROOM_TYPE_COUNT:
            return []
        room_type_snapshot = obj.core_snapshot or {}
        room_list = []
        for room in self._rooms(obj):
            room_snapshot = room.core_snapshot or {}
            room_views = room_snapshot.get("room_views") or []
            beds = room_snapshot.get("beds") or []
            room_view = room_snapshot.get("room_view") or (room_views[0] if room_views else None)
            room_view = room_view or room_type_snapshot.get("room_view")
            bed_type = room_snapshot.get("bed_type")
            if not bed_type and beds:
                bed_type = beds[0].get("bed_type") or beds[0]
            bed_type = bed_type or room_type_snapshot.get("bed_type")
            room_area = room_snapshot.get("room_area")
            if room_area is None:
                room_area = room_snapshot.get("size_sqft")
            if room_area is None:
                room_area = room_type_snapshot.get("room_area") or room_type_snapshot.get("size_sqft")
            area_unit = room_snapshot.get("area_unit") or room_type_snapshot.get("area_unit")
            room_list.append({
                "physical_room_id": room.id,
                "core_physical_room_id": room.core_physical_room_id,
                "room_number": room.room_number,
                "building_id": room.core_building_id,
                "building": room.building,
                "floor_id": room.core_floor_id,
                "floor": room.floor,
                "operational_status": room.status,
                "is_active": room.is_active,
                "ota_enabled": room.ota_enabled,
                "is_ota_selected": room.ota_enabled,
                "ota_sale_open": room.ota_sale_open,
                "ota_sale_status": (
                    "not_selected" if not room.ota_enabled
                    else "open" if room.ota_sale_open
                    else "closed"
                ),
                "active_ota_bookings": getattr(room, "active_ota_bookings", 0),
                "room_standard": room_snapshot.get("room_standard") or room_type_snapshot.get("room_standard"),
                "bed_type": bed_type,
                "room_view": room_view,
                "room_area": room_area,
                "area_unit": area_unit,
                "size_sqft": room_area if area_unit == "sqft" else room_snapshot.get("size_sqft"),
                "room_area_text": f"{room_area} {area_unit}" if room_area is not None and area_unit else None,
            })
        return room_list

    def get_total_room_count(self, obj):
        if obj.hotel.inventory_mode == Hotel.InventoryMode.ROOM_TYPE_COUNT:
            return obj.room_type_count_inventory
        return len(self._rooms(obj))

    def get_ota_enabled_room_count(self, obj):
        if obj.hotel.inventory_mode == Hotel.InventoryMode.ROOM_TYPE_COUNT:
            return obj.room_type_count_inventory
        return sum(1 for room in self._rooms(obj) if room.ota_enabled)

    class Meta:
        model = RoomType
        exclude = ["local_mmk_price", "foreign_mmk_price", "extra_bed_local_mmk_price", "extra_bed_foreign_mmk_price"]
        read_only_fields = ["extra_bed_local_usd_price", "extra_bed_foreign_usd_price", "hotel", "core_room_type_id", "name", "description", "cover_image_url", "max_adults", "max_children", "max_occupancy", "core_active", "core_snapshot", "synced_at", "room_price_setup", "local_mmk_price", "local_usd_price", "foreign_mmk_price", "foreign_usd_price"]


class MealPlanSerializer(serializers.ModelSerializer):
    core_business_id = serializers.IntegerField(source="hotel.core_business_id", read_only=True)
    includes_breakfast = serializers.BooleanField(read_only=True)

    class Meta:
        model = MealPlan
        fields = "__all__"
        read_only_fields = [
            "hotel", "core_meal_plan_id", "name", "description", "plan_type",
            "package_pricing_mode", "components", "included_meals", "meal_windows",
            "availability", "local_base_price", "local_usd_display_price",
            "foreign_base_price", "foreign_usd_display_price", "core_active",
            "core_snapshot", "synced_at",
        ]


class AdminMealPlanSerializer(MealPlanSerializer):
    effective_price = serializers.SerializerMethodField()
    currency = serializers.CharField(source="hotel.base_currency", read_only=True)
    usd_display = serializers.SerializerMethodField()

    def _guest_market(self):
        request = self.context.get("request")
        return request.query_params.get("guest_market", RatePlan.GuestMarket.LOCAL) if request else RatePlan.GuestMarket.LOCAL

    def get_effective_price(self, obj):
        value = (
            obj.foreign_base_price
            if self._guest_market() == RatePlan.GuestMarket.FOREIGN
            else obj.local_base_price
        )
        return f"{value:.2f}"

    def get_usd_display(self, obj):
        value = (
            obj.foreign_usd_display_price
            if self._guest_market() == RatePlan.GuestMarket.FOREIGN
            else obj.local_usd_display_price
        )
        return f"{value:.2f}" if value is not None else None

    def to_representation(self, instance):
        data = super().to_representation(instance)
        for field in (
            "local_base_price", "local_usd_display_price",
            "foreign_base_price", "foreign_usd_display_price",
        ):
            data.pop(field, None)
        return data


class RoomTypeMealPlanSerializer(serializers.ModelSerializer):
    meal_plan = MealPlanSerializer(read_only=True)
    effective_local_base_price = serializers.DecimalField(max_digits=14, decimal_places=2, read_only=True)
    effective_local_usd_display_price = serializers.DecimalField(max_digits=14, decimal_places=2, read_only=True, allow_null=True)
    effective_foreign_base_price = serializers.DecimalField(max_digits=14, decimal_places=2, read_only=True)
    effective_foreign_usd_display_price = serializers.DecimalField(max_digits=14, decimal_places=2, read_only=True, allow_null=True)

    class Meta:
        model = RoomTypeMealPlan
        fields = "__all__"
        read_only_fields = [
            "room_type", "meal_plan", "is_included", "is_default", "is_guest_selectable",
            "use_hotel_default_price", "pricing_mode", "local_base_price", "local_usd_display_price",
            "foreign_base_price", "foreign_usd_display_price", "core_snapshot", "synced_at",
        ]


class PhysicalRoomSerializer(serializers.ModelSerializer):
    hotel_id = serializers.IntegerField(source='hotel.id')
    room_type_id = serializers.IntegerField(source='room_type.id')
    class Meta:
        model = PhysicalRoom
        fields = "__all__"
        read_only_fields = ["hotel", "room_type", "core_physical_room_id", "room_number", "floor", "building", "is_active", "ota_enabled", "ota_sale_open"]

    def validate(self, attrs):
        if self.instance:
            from booking.pms_room_access import require_pms_room
            require_pms_room(self.instance)
        hotel = attrs.get("hotel", getattr(self.instance, "hotel", None))
        room_type = attrs.get("room_type", getattr(self.instance, "room_type", None))
        if hotel and room_type and room_type.hotel_id != hotel.id:
            raise serializers.ValidationError("Room type must belong to the selected hotel.")
        new_status = attrs.get("status")
        if self.instance and new_status and new_status != self.instance.status:
            if new_status == PhysicalRoom.Status.OUT_OF_SERVICE and self.instance.status not in {
                PhysicalRoom.Status.VACANT, PhysicalRoom.Status.CLEANING,
            }:
                raise serializers.ValidationError({
                    "status": "A room can only be marked out of service while vacant or cleaning."
                })
            if new_status == PhysicalRoom.Status.OUT_OF_SERVICE and RoomAssignment.objects.filter(
                physical_room=self.instance,
                released_at__isnull=True,
                booking_room__booking__status__in=[Booking.Status.CONFIRMED, Booking.Status.CHECKED_IN],
            ).exists():
                raise serializers.ValidationError({
                    "status": "A room with an active reservation or stay cannot be marked out of service."
                })
        return attrs


class OTARoomSelectionUpdateSerializer(serializers.Serializer):
    selected_room_ids = serializers.ListField(
        child=serializers.IntegerField(min_value=1), required=False, default=list,
    )
    deselected_room_ids = serializers.ListField(
        child=serializers.IntegerField(min_value=1), required=False, default=list,
    )

    def validate(self, attrs):
        selected = attrs["selected_room_ids"]
        deselected = attrs["deselected_room_ids"]
        if len(selected) != len(set(selected)):
            raise serializers.ValidationError({"selected_room_ids": "Duplicate room IDs are not allowed."})
        if len(deselected) != len(set(deselected)):
            raise serializers.ValidationError({"deselected_room_ids": "Duplicate room IDs are not allowed."})
        overlap = sorted(set(selected).intersection(deselected))
        if overlap:
            raise serializers.ValidationError({
                "room_ids": f"The same room cannot be selected and deselected: {overlap}."
            })
        if not selected and not deselected:
            raise serializers.ValidationError("At least one selected or deselected room ID is required.")
        return attrs


class OTAInventoryModeUpdateSerializer(serializers.Serializer):
    inventory_mode = serializers.ChoiceField(choices=Hotel.InventoryMode.choices)


class OTAInventoryRoomTypeSerializer(serializers.Serializer):
    room_type_id = serializers.IntegerField(min_value=1)
    total_rooms = serializers.IntegerField(min_value=0, max_value=32767)


class OTAInventoryUpdateSerializer(serializers.Serializer):
    room_types = OTAInventoryRoomTypeSerializer(many=True, allow_empty=False)

    def validate_room_types(self, value):
        room_type_ids = [item["room_type_id"] for item in value]
        if len(room_type_ids) != len(set(room_type_ids)):
            raise serializers.ValidationError("Duplicate room type IDs are not allowed.")
        return value


class OTAInventoryClosureSerializer(serializers.ModelSerializer):
    start_date = serializers.DateField(required=False)
    end_date = serializers.DateField(required=False, allow_null=True)
    closed_room_count = serializers.SerializerMethodField()
    room_type_name = serializers.CharField(source="room_type.name", read_only=True)
    core_room_type_id = serializers.IntegerField(
        source="room_type.core_room_type_id", read_only=True,
    )

    class Meta:
        model = OTAInventoryClosure
        fields = "__all__"
        read_only_fields = [
            "created_by_core_user_id", "reopened_at", "closed_room_count",
            "created_at", "updated_at",
        ]

    @staticmethod
    def get_closed_room_count(obj):
        return (
            obj.room_type.room_type_count_inventory
            if obj.close_all
            else obj.rooms_to_close
        )

    def validate(self, attrs):
        validate_request_business_scope(self, attrs)
        room_type = attrs.get("room_type", getattr(self.instance, "room_type", None))
        start_date = attrs.get("start_date", getattr(self.instance, "start_date", None))
        end_date = attrs.get("end_date", getattr(self.instance, "end_date", None))
        closure_mode = attrs.get(
            "closure_mode",
            getattr(self.instance, "closure_mode", OTAInventoryClosure.ClosureMode.SCHEDULED),
        )
        close_all = attrs.get("close_all", getattr(self.instance, "close_all", False))
        rooms_to_close = attrs.get(
            "rooms_to_close", getattr(self.instance, "rooms_to_close", 0),
        )
        if (
            room_type
            and room_type.hotel.inventory_mode != Hotel.InventoryMode.ROOM_TYPE_COUNT
        ):
            raise serializers.ValidationError(
                "Scheduled room-count closures require room_type_count inventory mode."
            )
        if room_type and room_type.room_type_count_inventory <= 0:
            raise serializers.ValidationError({
                "room_type": "Add at least one OTA room before creating a closure."
            })
        if closure_mode == OTAInventoryClosure.ClosureMode.CLOSE_NOW:
            attrs["start_date"] = (
                self.instance.start_date
                if self.instance
                and self.instance.closure_mode == OTAInventoryClosure.ClosureMode.CLOSE_NOW
                else timezone.localdate()
            )
            attrs["end_date"] = None
        elif not start_date or not end_date:
            raise serializers.ValidationError({
                "date_range": "start_date and end_date are required for a scheduled closure."
            })
        elif end_date < start_date:
            raise serializers.ValidationError({"end_date": "Must be on or after start_date."})
        if not close_all and rooms_to_close <= 0:
            raise serializers.ValidationError({
                "rooms_to_close": "Enter at least one room or set close_all to true.",
            })
        if (
            room_type
            and not close_all
            and rooms_to_close > room_type.room_type_count_inventory
        ):
            raise serializers.ValidationError({
                "rooms_to_close": (
                    "Cannot close more than the "
                    f"{room_type.room_type_count_inventory} OTA rooms available."
                )
            })
        if close_all:
            attrs["rooms_to_close"] = 0

        if room_type:
            active_closures = OTAInventoryClosure.objects.filter(
                room_type=room_type,
                reopened_at__isnull=True,
            )
            if self.instance:
                active_closures = active_closures.exclude(pk=self.instance.pk)
            if closure_mode == OTAInventoryClosure.ClosureMode.CLOSE_NOW:
                if active_closures.filter(
                    closure_mode=OTAInventoryClosure.ClosureMode.CLOSE_NOW,
                ).exists():
                    raise serializers.ValidationError({
                        "closure_mode": (
                            "An active close-now condition already exists for this room type. "
                            "Delete or reopen it before creating another one."
                        )
                    })
            else:
                overlapping = active_closures.filter(
                    closure_mode=OTAInventoryClosure.ClosureMode.SCHEDULED,
                    start_date__lte=end_date,
                    end_date__gte=start_date,
                )
                if overlapping.exists():
                    raise serializers.ValidationError({
                        "date_range": (
                            "This date range overlaps an existing scheduled closure. "
                            "Delete the existing closure before creating another one."
                        )
                    })
        return attrs


class PhysicalRoomBlockSerializer(serializers.ModelSerializer):
    class Meta:
        model = PhysicalRoomBlock
        fields = "__all__"
        read_only_fields = ["created_at", "updated_at"]

    def validate(self, attrs):
        room = attrs.get("physical_room", getattr(self.instance, "physical_room", None))
        from booking.pms_room_access import require_pms_room
        if self.instance:
            require_pms_room(self.instance.physical_room)
        if room:
            require_pms_room(room)
        start_date = attrs.get("start_date", getattr(self.instance, "start_date", None))
        end_date = attrs.get("end_date", getattr(self.instance, "end_date", None))
        is_active = attrs.get("is_active", getattr(self.instance, "is_active", True))
        request = self.context.get("request")
        core_business_id = getattr(request, "booking_core_business_id", None) if request else None
        if core_business_id and room and room.hotel.core_business_id != core_business_id:
            raise serializers.ValidationError({"physical_room": "Room does not belong to this business."})
        if start_date and end_date and end_date < start_date:
            raise serializers.ValidationError({"end_date": "Must be on or after start_date."})
        if not (room and start_date and end_date and is_active):
            return attrs
        booking_conflicts = RoomAssignment.objects.filter(
            physical_room=room,
            released_at__isnull=True,
            booking_room__booking__status__in=[Booking.Status.CONFIRMED, Booking.Status.CHECKED_IN],
            booking_room__booking__check_in__lte=end_date,
            booking_room__booking__check_out__gt=start_date,
        ).select_related("booking_room__booking").order_by(
            "booking_room__booking__check_in", "booking_room__booking__reference",
        )
        conflict_details = []
        conflict_bookings = []
        seen_booking_ids = set()
        for assignment in booking_conflicts:
            booking = assignment.booking_room.booking
            if booking.id in seen_booking_ids:
                continue
            seen_booking_ids.add(booking.id)
            display_status = (
                "occupied" if booking.status == Booking.Status.CHECKED_IN else "reserved"
            )
            overlap_start = max(start_date, booking.check_in)
            overlap_end = min(end_date, booking.check_out - timedelta(days=1))
            conflict_details.append(
                f"Booking {booking.reference} ({display_status}) is from "
                f"{booking.check_in} to {booking.check_out} and conflicts from "
                f"{overlap_start} to {overlap_end}."
            )
            conflict_bookings.append({
                "booking_id": str(booking.id),
                "reference": booking.reference,
                "status": display_status,
                "booking_status": booking.status,
                **booking.hotel_ota_status_payload,
                "contact_name": booking.contact_name,
                "check_in": str(booking.check_in),
                "check_out": str(booking.check_out),
                "conflict_start_date": str(overlap_start),
                "conflict_end_date": str(overlap_end),
            })
        if conflict_details:
            raise serializers.ValidationError({
                "date_range": " ".join(conflict_details),
                "conflict_bookings": conflict_bookings,
            })
        overlapping_blocks = PhysicalRoomBlock.objects.filter(
            physical_room=room,
            is_active=True,
            start_date__lte=end_date,
            end_date__gte=start_date,
        )
        if self.instance:
            overlapping_blocks = overlapping_blocks.exclude(pk=self.instance.pk)
        if overlapping_blocks.exists():
            raise serializers.ValidationError({"date_range": "This room already has an overlapping block."})
        return attrs


class PhysicalRoomActionHistorySerializer(serializers.ModelSerializer):
    action = serializers.SerializerMethodField()
    raw_action = serializers.CharField(source="action", read_only=True)
    created_at = serializers.DateTimeField(
        read_only=True,
        default_timezone=datetime_timezone.utc,
    )
    performed_at = serializers.DateTimeField(
        source="created_at",
        read_only=True,
        default_timezone=datetime_timezone.utc,
    )
    action_label = serializers.SerializerMethodField()
    actor_type_label = serializers.CharField(source="get_actor_type_display", read_only=True)
    actor = serializers.SerializerMethodField()
    guest = serializers.SerializerMethodField()
    booking_reference = serializers.CharField(source="booking.reference", read_only=True, allow_null=True)
    booking_code = serializers.CharField(source="booking.booking_code", read_only=True, allow_null=True)
    source = serializers.CharField(source="booking.source", read_only=True, allow_null=True)
    source_name = serializers.CharField(source="booking.source_name", read_only=True, allow_null=True)
    source_label = serializers.CharField(source="booking.get_source_display", read_only=True, allow_null=True)
    booking_source = serializers.CharField(source="booking.source", read_only=True, allow_null=True)
    booking_source_label = serializers.CharField(source="booking.get_source_display", read_only=True, allow_null=True)
    guest_name = serializers.CharField(source="booking.contact_name", read_only=True, allow_null=True)
    invoice_numbers = serializers.SerializerMethodField()
    invoice_url = serializers.SerializerMethodField()
    receipt_url = serializers.SerializerMethodField()
    metadata = serializers.SerializerMethodField()

    class Meta:
        model = PhysicalRoomActionHistory
        fields = [
            "id", "physical_room", "action", "raw_action", "action_label",
            "created_at", "performed_at", "actor", "guest",
            "old_status", "new_status", "note", "actor_type", "actor_type_label",
            "actor_core_user_id", "booking", "booking_reference", "booking_code",
            "source", "source_name", "source_label",
            "booking_source", "booking_source_label", "guest_name",
            "block", "invoice_numbers", "invoice_url", "receipt_url", "metadata",
        ]
        read_only_fields = fields

    ACTION_PRESENTATION = {
        PhysicalRoomActionHistory.Action.CLEANING_COMPLETED: ("cleaned", "Cleaned"),
        PhysicalRoomActionHistory.Action.VACANT: ("cleaned", "Cleaned"),
        PhysicalRoomActionHistory.Action.OUT_OF_SERVICE_STARTED: ("out_of_service", "Out of Service"),
        PhysicalRoomActionHistory.Action.OUT_OF_SERVICE_ENDED: ("oos_repaired", "OOS Repaired"),
    }

    def get_action(self, obj):
        if (
            obj.action == PhysicalRoomActionHistory.Action.RESERVED
            and obj.booking_id
            and obj.booking.source == Booking.Source.OTA
        ):
            return "ota"
        return self.ACTION_PRESENTATION.get(obj.action, (obj.action, obj.get_action_display()))[0]

    def get_action_label(self, obj):
        if (
            obj.action == PhysicalRoomActionHistory.Action.RESERVED
            and obj.booking_id
            and obj.booking.source == Booking.Source.OTA
        ):
            return "OTA"
        return self.ACTION_PRESENTATION.get(obj.action, (obj.action, obj.get_action_display()))[1]

    def get_actor(self, obj):
        return {
            "type": obj.actor_type,
            "type_label": obj.get_actor_type_display(),
            "core_user_id": obj.actor_core_user_id,
            "name": obj.metadata.get("actor_name") or None,
            "email": obj.metadata.get("actor_email") or None,
        }

    def get_guest(self, obj):
        if not obj.booking_id:
            return None
        return {
            "name": obj.booking.contact_name,
            "phone": obj.booking.contact_phone,
        }

    def get_invoice_numbers(self, obj):
        if not obj.booking_id:
            return []
        return [payment.invoice_number for payment in obj.booking.payments.all()]

    @staticmethod
    def get_metadata(obj):
        return {
            key: value for key, value in (obj.metadata or {}).items()
            if key != "_history_invoice_id"
        }

    @staticmethod
    def _event_invoice(obj):
        if not obj.booking_id:
            return None
        invoices = list(obj.booking.invoices.all())
        stored_invoice_id = (obj.metadata or {}).get("_history_invoice_id")
        if stored_invoice_id:
            return next((
                invoice for invoice in invoices
                if str(invoice.id) == str(stored_invoice_id)
                and invoice.status != Invoice.Status.VOID
            ), None)
        if obj.action == PhysicalRoomActionHistory.Action.RESERVED:
            return next((
                invoice for invoice in invoices
                if invoice.invoice_type == Invoice.Type.ROOM_BOOKING
                and invoice.status != Invoice.Status.VOID
            ), None)
        previous_action = {
            PhysicalRoomActionHistory.Action.CHECKED_IN: PhysicalRoomActionHistory.Action.RESERVED,
            PhysicalRoomActionHistory.Action.CHECKED_OUT: PhysicalRoomActionHistory.Action.CHECKED_IN,
        }.get(obj.action)
        if not previous_action:
            return None
        previous_event = PhysicalRoomActionHistory.objects.filter(
            physical_room_id=obj.physical_room_id,
            booking_id=obj.booking_id,
            action=previous_action,
            created_at__lt=obj.created_at,
        ).order_by("-created_at", "-id").first()
        cutoff = previous_event.created_at if previous_event else obj.booking.created_at
        payments_by_invoice = {}
        for payment in obj.booking.payments.all():
            if payment.invoice_id and payment.receipt_number:
                payments_by_invoice.setdefault(payment.invoice_id, []).append(payment)
        candidates = []
        for invoice in invoices:
            if invoice.status == Invoice.Status.VOID:
                continue
            activity_times = [invoice.issued_at]
            if invoice.updated_at <= obj.created_at:
                activity_times.append(invoice.updated_at)
            activity_times.extend(
                payment.created_at
                for payment in payments_by_invoice.get(invoice.id, [])
            )
            relevant_times = [
                activity_time for activity_time in activity_times
                if cutoff < activity_time <= obj.created_at
            ]
            if relevant_times:
                candidates.append((max(relevant_times), invoice))
        return max(candidates, key=lambda item: (item[0], str(item[1].id)))[1] if candidates else None

    def get_invoice_url(self, obj):
        invoice = self._event_invoice(obj)
        if not invoice:
            return None
        return (
            f"/api/v1/public/bookings/{obj.booking.public_token}/"
            f"invoices/{invoice.id}/pdf/"
        )

    def get_receipt_url(self, obj):
        return booking_receipt_url(obj.booking) if obj.booking_id else None


class RatePlanSerializer(serializers.ModelSerializer):
    def to_representation(self, instance):
        data = super().to_representation(instance)
        market = self.context.get('guest_market') or (
            instance.guest_market if instance.guest_market != RatePlan.GuestMarket.ALL else RatePlan.GuestMarket.LOCAL
        )
        base, usd = extra_bed_amounts(instance.room_type, market)
        data.update(extra_bed_price_set_up=extra_bed_price_is_set_up(instance.room_type, market), extra_bed_base_price=base, extra_bed_usd_display_price=usd, extra_bed_price=base)
        return data

    class Meta:
        model = RatePlan
        fields = "__all__"
        read_only_fields = ["core_rate_plan_id", "source", "is_default"]
        extra_kwargs = {
            "base_price": {"min_value": Decimal("0")},
            "usd_display_price": {"min_value": Decimal("0"), "required": False, "allow_null": True},
            "extra_bed_base_price": {"min_value": Decimal("0")},
            "extra_bed_usd_display_price": {"min_value": Decimal("0"), "required": False, "allow_null": True},
            "default_price": {"min_value": Decimal("0"), "required": False},
            "extra_bed_price": {"min_value": Decimal("0")},
        }

    def validate(self, attrs):
        validate_request_business_scope(self, attrs)
        if self.instance and self.instance.source == RatePlan.Source.CORE:
            raise serializers.ValidationError("Core-generated default RatePlans are read-only.")
        if self.instance and "room_type" in attrs and attrs["room_type"] != self.instance.room_type:
            raise serializers.ValidationError({"room_type": "A RatePlan cannot be moved to another room type."})
        if "base_price" not in attrs and "default_price" in attrs:
            attrs["base_price"] = attrs["default_price"]
        if "default_price" not in attrs and "base_price" in attrs:
            attrs["default_price"] = attrs["base_price"]
        if self.instance is None and "base_price" not in attrs:
            raise serializers.ValidationError({"base_price": "This field is required."})
        if "extra_bed_base_price" not in attrs and "extra_bed_price" in attrs:
            attrs["extra_bed_base_price"] = attrs["extra_bed_price"]
        if "extra_bed_price" not in attrs and "extra_bed_base_price" in attrs:
            attrs["extra_bed_price"] = attrs["extra_bed_base_price"]
        room_type = attrs.get("room_type", getattr(self.instance, "room_type", None))
        if room_type:
            attrs["currency"] = room_type.hotel.base_currency
        return attrs


class CoreEventSerializer(serializers.Serializer):
    event_id = serializers.UUIDField()
    event_type = serializers.ChoiceField(choices=[
        "direct_booking.activated",
        "direct_booking.reconcile",
        "direct_booking.catalog_changed",
        "direct_booking.trial_activated",
        "direct_booking.trial_expired",
        "direct_booking.revoked",
        "direct_booking.expired",
    ])
    business_id = serializers.IntegerField(min_value=1)
    payload = serializers.JSONField(required=False, default=dict)


class DailyInventorySerializer(serializers.ModelSerializer):
    available_rooms = serializers.IntegerField(read_only=True)

    class Meta:
        model = DailyInventory
        fields = "__all__"
        read_only_fields = ["held_rooms", "reserved_rooms"]

    def validate(self, attrs):
        validate_request_business_scope(self, attrs)
        return attrs


class DailyInventoryBulkUpsertSerializer(serializers.Serializer):
    room_type_id = serializers.PrimaryKeyRelatedField(
        source="room_type",
        queryset=RoomType.objects.select_related("hotel"),
    )
    start_date = serializers.DateField()
    end_date = serializers.DateField()
    total_rooms = serializers.IntegerField(min_value=0, max_value=10000)
    stop_sell = serializers.BooleanField(default=False)

    def validate(self, attrs):
        validate_request_business_scope(self, attrs)
        if attrs["end_date"] < attrs["start_date"]:
            raise serializers.ValidationError({"end_date": "Must be on or after start_date."})
        if (attrs["end_date"] - attrs["start_date"]).days + 1 > 731:
            raise serializers.ValidationError({"end_date": "A single update cannot exceed 731 days."})
        return attrs


class DailyRateSerializer(serializers.ModelSerializer):
    class Meta:
        model = DailyRate
        fields = "__all__"
        extra_kwargs = {
            "base_price": {"min_value": Decimal("0")},
            "usd_display_price": {"min_value": Decimal("0"), "required": False, "allow_null": True},
            "price": {"min_value": Decimal("0"), "required": False},
        }

    def validate(self, attrs):
        validate_request_business_scope(self, attrs)
        submitted = set(getattr(self, "initial_data", {}).keys())
        if "base_price" not in attrs and "price" in attrs:
            attrs["base_price"] = attrs["price"]
        if "price" not in attrs and "base_price" in attrs:
            attrs["price"] = attrs["base_price"]
        if self.instance is None and not submitted.intersection({"base_price", "price"}):
            raise serializers.ValidationError({"price": "This field is required. Use base_price for the new API."})
        return attrs


class DailyRateBulkUpsertSerializer(serializers.Serializer):
    rate_plan_id = serializers.PrimaryKeyRelatedField(
        source="rate_plan",
        queryset=RatePlan.objects.all(),
    )
    start_date = serializers.DateField()
    end_date = serializers.DateField()
    base_price = serializers.DecimalField(max_digits=14, decimal_places=2, min_value=Decimal("0"), required=False)
    usd_display_price = serializers.DecimalField(max_digits=14, decimal_places=2, min_value=Decimal("0"), required=False, allow_null=True)
    price = serializers.DecimalField(max_digits=14, decimal_places=2, min_value=Decimal("0"), required=False)
    min_stay = serializers.IntegerField(min_value=1, max_value=365, default=1)
    closed_to_arrival = serializers.BooleanField(default=False)
    closed_to_departure = serializers.BooleanField(default=False)

    def validate(self, attrs):
        validate_request_business_scope(self, attrs)
        if "base_price" not in attrs and "price" in attrs:
            attrs["base_price"] = attrs["price"]
        if "price" not in attrs and "base_price" in attrs:
            attrs["price"] = attrs["base_price"]
        if "base_price" not in attrs:
            raise serializers.ValidationError({"base_price": "This field is required."})
        if attrs["end_date"] < attrs["start_date"]:
            raise serializers.ValidationError({"end_date": "Must be on or after start_date."})
        number_of_days = (attrs["end_date"] - attrs["start_date"]).days + 1
        if number_of_days > 731:
            raise serializers.ValidationError({"end_date": "A single update cannot exceed 731 days."})
        return attrs


class RatePeriodSerializer(serializers.ModelSerializer):
    class Meta:
        model = RatePeriod
        fields = "__all__"
        read_only_fields = ["created_at", "updated_at"]
        extra_kwargs = {
            "base_price": {"min_value": Decimal("0")},
            "usd_display_price": {"min_value": Decimal("0"), "required": False, "allow_null": True},
            "price": {"min_value": Decimal("0"), "required": False},
        }

    def validate(self, attrs):
        validate_request_business_scope(self, attrs)
        submitted = set(getattr(self, "initial_data", {}).keys())
        if "base_price" not in attrs and "price" in attrs:
            attrs["base_price"] = attrs["price"]
        if "price" not in attrs and "base_price" in attrs:
            attrs["price"] = attrs["base_price"]
        if self.instance is None and not submitted.intersection({"base_price", "price"}):
            raise serializers.ValidationError({"base_price": "This field is required."})
        rate_plan = attrs.get("rate_plan", getattr(self.instance, "rate_plan", None))
        start_date = attrs.get("start_date", getattr(self.instance, "start_date", None))
        end_date = attrs.get("end_date", getattr(self.instance, "end_date", None))
        if end_date and end_date < start_date:
            raise serializers.ValidationError({"end_date": "Must be on or after start_date."})

        if attrs.get("is_active", getattr(self.instance, "is_active", True)):
            queryset = RatePeriod.objects.filter(rate_plan=rate_plan, is_active=True)
            if self.instance:
                queryset = queryset.exclude(pk=self.instance.pk)
            # Existing starts before this period ends, and existing ends after this period starts.
            if end_date:
                queryset = queryset.filter(start_date__lte=end_date)
            queryset = queryset.filter(Q(end_date__isnull=True) | Q(end_date__gte=start_date))
            if queryset.exists():
                raise serializers.ValidationError("An active rate period overlaps this date range.")
        return attrs


class AddOnSerializer(serializers.ModelSerializer):
    class Meta:
        model = AddOn
        fields = "__all__"
        read_only_fields = ["template"]

    def validate(self, attrs):
        validate_request_business_scope(self, attrs)
        service_type = attrs.get("service_type", getattr(self.instance, "service_type", "custom"))
        template = AddOnTemplate.objects.filter(
            code=service_type,
            status=AddOnTemplate.Status.PUBLISHED,
        ).order_by("-version", "-id").first()
        if template is None:
            raise serializers.ValidationError({"service_type": "No published template exists for this service type."})

        pricing_unit = attrs.get("pricing_unit", getattr(self.instance, "pricing_unit", AddOn.PricingUnit.PER_BOOKING))
        if pricing_unit not in template.allowed_pricing_units:
            allowed = ", ".join(template.allowed_pricing_units)
            raise serializers.ValidationError({"pricing_unit": f"Allowed values for this service type: {allowed}."})

        if "configuration_schema" in attrs:
            try:
                attrs["configuration_schema"] = normalize_configuration_schema(attrs["configuration_schema"])
            except ValueError as exc:
                raise serializers.ValidationError({"configuration_schema": str(exc)}) from exc
        elif self.instance is None or "service_type" in attrs:
            attrs["configuration_schema"] = template.configuration_schema
        if self.instance is None or "service_type" in attrs:
            attrs["template"] = template
        return attrs


class AddOnTemplateSerializer(serializers.ModelSerializer):
    code = serializers.SlugField(max_length=80)
    type = serializers.CharField(source="code", read_only=True)

    class Meta:
        model = AddOnTemplate
        fields = "__all__"
        read_only_fields = ["version", "created_by_core_user_id", "published_at", "created_at", "updated_at"]
        validators = []

    def validate_allowed_pricing_units(self, value):
        allowed = {choice for choice, _ in AddOn.PricingUnit.choices}
        if not isinstance(value, list) or not value:
            raise serializers.ValidationError("At least one pricing unit is required.")
        if any(item not in allowed for item in value):
            raise serializers.ValidationError("Contains an unsupported pricing unit.")
        return list(dict.fromkeys(value))

    def validate_configuration_schema(self, value):
        try:
            return normalize_configuration_schema(value)
        except ValueError as exc:
            raise serializers.ValidationError(str(exc)) from exc


class AddOnTemplateRequestSerializer(serializers.ModelSerializer):
    core_business_id = serializers.IntegerField(source="hotel.core_business_id", read_only=True)
    hotel_name = serializers.CharField(source="hotel.name", read_only=True)
    approved_template_data = AddOnTemplateSerializer(source="approved_template", read_only=True)

    class Meta:
        model = AddOnTemplateRequest
        fields = "__all__"
        read_only_fields = [
            "hotel", "status", "requested_by_core_user_id", "reviewed_by_core_user_id",
            "admin_note", "approved_template", "created_at", "updated_at", "reviewed_at",
        ]

    def validate_suggested_pricing_units(self, value):
        allowed = {choice for choice, _ in AddOn.PricingUnit.choices}
        if not isinstance(value, list) or not value or any(item not in allowed for item in value):
            raise serializers.ValidationError("Use one or more supported pricing units.")
        return list(dict.fromkeys(value))

    def validate_suggested_schema(self, value):
        try:
            return normalize_configuration_schema(value)
        except ValueError as exc:
            raise serializers.ValidationError(str(exc)) from exc


class AddOnTemplateApprovalSerializer(serializers.Serializer):
    code = serializers.SlugField(max_length=80)
    name = serializers.CharField(max_length=255, required=False)
    description = serializers.CharField(required=False, allow_blank=True)
    allowed_pricing_units = serializers.ListField(child=serializers.ChoiceField(choices=AddOn.PricingUnit.choices), required=False)
    configuration_schema = serializers.JSONField(required=False)
    admin_note = serializers.CharField(required=False, allow_blank=True)

    def validate_configuration_schema(self, value):
        try:
            return normalize_configuration_schema(value)
        except ValueError as exc:
            raise serializers.ValidationError(str(exc)) from exc


class AddOnTemplateRejectionSerializer(serializers.Serializer):
    admin_note = serializers.CharField(allow_blank=False)


class GuestSerializer(serializers.ModelSerializer):
    documents = serializers.SerializerMethodField()

    def get_documents(self, obj):
        return [
            {
                "id": document.id,
                "document_type": document.document_type,
                "document_number": document.document_number,
                "file_url": document.file.url if document.file else None,
                "is_verified": document.is_verified,
                "verified_at": document.verified_at,
                "uploaded_at": document.uploaded_at,
            }
            for document in obj.identity_documents.all()
        ]

    class Meta:
        model = Guest
        exclude = ["booking"]


class BookingRoomNightSerializer(serializers.ModelSerializer):
    class Meta:
        model = BookingRoomNight
        exclude = ["booking_room", "rate_snapshot"]


class BookingRoomSerializer(serializers.ModelSerializer):
    bed_type = serializers.SerializerMethodField()
    beds = serializers.SerializerMethodField()

    @staticmethod
    def get_bed_type(obj):
        return snapshot_bed_type(obj.room_type.core_snapshot)

    @staticmethod
    def get_beds(obj):
        return (obj.room_type.core_snapshot or {}).get("beds") or []

    room_views = serializers.SerializerMethodField()

    @staticmethod
    def get_room_views(obj):
        return snapshot_room_views(obj.room_type.core_snapshot)

    nights = BookingRoomNightSerializer(many=True, read_only=True)
    room_type_name = serializers.CharField(source="room_type.name", read_only=True)
    room_type_id = serializers.CharField(source="room_type.id", read_only=True)
    rate_plan = serializers.SerializerMethodField()
    rate_plan_id = serializers.IntegerField(source="rate_plan.id", read_only=True)
    rate_plan_name = serializers.CharField(source="rate_plan.name", read_only=True)
    assigned_physical_rooms = serializers.SerializerMethodField()
    breakfast = serializers.SerializerMethodField()
    breakfast_selected = serializers.SerializerMethodField()
    meal_plans = serializers.SerializerMethodField()
    meal_plan_ids = serializers.SerializerMethodField()
    extra_bed_count = serializers.IntegerField(source="extra_beds", read_only=True)
    preferences = serializers.SerializerMethodField()
    preference_details = serializers.SerializerMethodField()

    @staticmethod
    def get_preferences(obj):
        """Return the supported preference values submitted for this room."""
        return (obj.preference_snapshot or {}).get("requested") or {}

    @staticmethod
    def get_preference_details(obj):
        """Return resolved preference labels and pricing for display clients."""
        snapshot = obj.preference_snapshot or {}
        details = dict(snapshot.get("selected") or {})
        preference_standard = (snapshot.get("requested") or {}).get("preference_standard")
        if preference_standard and "preference_standard" not in details:
            details["preference_standard"] = {
                "value": preference_standard,
                "label": preference_standard.replace("_", " ").title(),
            }
        return details

    @staticmethod
    def get_rate_plan(obj):
        """Return the booked snapshot while retaining live identifiers/state."""
        plan = obj.rate_plan
        snapshot = obj.rate_plan_snapshot or {}
        data = RatePlanSerializer(plan).data
        for field in (
            "code", "name", "base_price", "usd_display_price",
            "extra_bed_base_price", "extra_bed_usd_display_price",
            "breakfast_included", "refundable", "cancellation_policy",
        ):
            if field in snapshot:
                data[field] = snapshot[field]
        data["base_currency"] = snapshot.get("base_currency") or data.get("currency")
        return data

    def get_breakfast(self, obj):
        return obj.breakfast_snapshot or {}

    def get_breakfast_selected(self, obj):
        return bool((obj.breakfast_snapshot or {}).get("selected"))

    @staticmethod
    def get_meal_plans(obj):
        snapshots = obj.meal_plan_snapshots or []
        if not snapshots and obj.meal_plan_snapshot:
            snapshots = [obj.meal_plan_snapshot]
        return snapshots

    def get_meal_plan_ids(self, obj):
        return [
            snapshot["meal_plan_id"]
            for snapshot in self.get_meal_plans(obj)
            if snapshot.get("meal_plan_id") is not None
        ]

    def get_assigned_physical_rooms(self, obj):
        return [
            {
                "assignment_id": assignment.id,
                "id": assignment.physical_room_id,
                "core_physical_room_id": assignment.physical_room.core_physical_room_id,
                "room_number": assignment.physical_room.room_number,
                "floor": assignment.physical_room.floor,
                "building": assignment.physical_room.building,
                "status": assignment.physical_room.status,
                "assigned_at": assignment.assigned_at,
            }
            for assignment in obj.assignments.all()
            if assignment.released_at is None
        ]

    class Meta:
        model = BookingRoom
        # fields = "__all__"
        exclude = ["room_type"]


class BookingDetailRoomSerializer(BookingRoomSerializer):
    nights = serializers.IntegerField(source="booking.nights", read_only=True)
    room_type = PublicOTARoomTypeCatalogSerializer(read_only=True)
    assigned_physical_rooms = serializers.SerializerMethodField()

    def get_assigned_physical_rooms(self, obj):
        rows = []
        room_type_snapshot = obj.room_type.core_snapshot or {}
        for assignment in obj.assignments.all():
            if assignment.released_at is not None:
                continue
            room = assignment.physical_room
            snapshot = room.core_snapshot or {}
            room_views = snapshot_room_views(snapshot)
            beds = snapshot.get("beds") or []
            bed_type = snapshot.get("bed_type")
            if not bed_type and beds:
                bed_type = beds[0].get("bed_type") or beds[0]
            room_area = snapshot.get("room_area")
            if room_area is None:
                room_area = snapshot.get("size_sqft")
            if room_area is None:
                room_area = room_type_snapshot.get("room_area") or room_type_snapshot.get("size_sqft")
            area_unit = snapshot.get("area_unit") or room_type_snapshot.get("area_unit")
            rows.append({
                "assignment_id": assignment.id,
                "id": room.id,
                "core_physical_room_id": room.core_physical_room_id,
                "room_type_id": room.room_type_id,
                "core_room_type_id": room.room_type.core_room_type_id,
                "room_type_name": room.room_type.name,
                "room_number": room.room_number,
                "building_id": room.core_building_id,
                "building": room.building,
                "floor_id": room.core_floor_id,
                "floor": room.floor,
                "status": room.status,
                "note": room.note,
                "is_active": room.is_active,
                "ota_enabled": room.ota_enabled,
                "ota_sale_open": room.ota_sale_open,
                "room_standard": snapshot.get("room_standard") or room_type_snapshot.get("room_standard"),
                "bed_type": snapshot_bed_type(snapshot) or snapshot_bed_type(room_type_snapshot),
                "beds": beds or room_type_snapshot.get("beds") or [],
                "room_view": snapshot.get("room_view") or (room_views[0] if room_views else None) or room_type_snapshot.get("room_view"),
                "room_views": room_views or snapshot_room_views(room_type_snapshot),
                "room_area": room_area,
                "area_unit": area_unit,
                "size_sqft": room_area if area_unit == "sqft" else snapshot.get("size_sqft"),
                "room_area_text": f"{room_area} {area_unit}" if room_area is not None and area_unit else None,
                "assigned_at": assignment.assigned_at,
            })
        return rows

    class Meta:
        model = BookingRoom
        fields = "__all__"


class BookingHistoryRoomSerializer(BookingRoomSerializer):
    photos = serializers.SerializerMethodField()

    def get_photos(self, obj):
        photos = (obj.room_type_snapshot or {}).get("photos")
        if photos is None:
            photos = (obj.room_type.core_snapshot or {}).get("photos")
        if photos:
            return photos
        if obj.room_type.cover_image_url:
            return [{"image": obj.room_type.cover_image_url, "is_cover": True}]
        return []


class BookingAddOnSerializer(serializers.ModelSerializer):
    name = serializers.CharField(source="add_on.name", read_only=True)

    class Meta:
        model = BookingAddOn
        fields = "__all__"


class PaymentSerializer(serializers.ModelSerializer):
    payment_method = serializers.SerializerMethodField()
    payment_method_label = serializers.SerializerMethodField(method_name="get_payment_method")

    @staticmethod
    def get_payment_method(obj):
        metadata = obj.metadata or {}
        aya = metadata.get("aya") or {}
        core = metadata.get("core_payment") or {}
        raw = (aya.get("card_type_name") or aya.get("cardTypeName")
               or core.get("payment_method") or aya.get("channel")
               or metadata.get("payment_method"))
        if not raw:
            return None
        raw = str(raw).strip()
        labels = {"mmqr": "MMQR", "mpu": "MPU", "visa": "Visa",
                  "mastercard": "Mastercard", "jcb": "JCB", "ayapay": "AYA Pay"}
        key = raw.lower().replace("_", "").replace(" ", "").replace("-", "")
        return labels.get(key, raw) or None

    current_invoice_number = serializers.CharField(source="invoice.invoice_number", read_only=True)
    receipt_pdf_url = serializers.SerializerMethodField()

    def get_receipt_pdf_url(self, obj):
        if not obj.receipt_number:
            return None
        path = f"/api/v1/public/bookings/{obj.booking.public_token}/receipts/{obj.id}/pdf/"
        request = self.context.get("request")
        return request.build_absolute_uri(path) if request else path

    class Meta:
        model = Payment
        fields = "__all__"


class InvoiceLineSerializer(serializers.ModelSerializer):
    title = serializers.SerializerMethodField()
    description = serializers.SerializerMethodField()
    quantity = serializers.SerializerMethodField()

    @staticmethod
    def _display_parts(obj):
        metadata = obj.metadata or {}
        raw = obj.description or ""
        if metadata.get("line_type") == "manual_charge":
            return None, raw

        title = metadata.get("display_title")
        description = metadata.get("display_description")
        if metadata.get("rate_type") in {"hourly", "day", "night"}:
            from booking.hourly_booking_pricing import room_charge_description
            description = room_charge_description(dict(metadata, quantity=obj.quantity,
                unit_price=obj.unit_price, currency=obj.invoice.currency)) or description
        if title:
            return title, description

        included_match = re.match(
            r"^(?P<title>.*?) x \d+ \(Included in Room Price\)$",
            raw,
            re.IGNORECASE,
        )
        if included_match:
            return included_match.group("title"), "Included in Room Price"

        match = re.match(
            r"^(?P<title>.*?) x (?P<quantity>\d+) x (?P<nights>\d+) Nights?",
            raw,
            re.IGNORECASE,
        )
        if match:
            quantity = int(match.group("quantity"))
            nights = int(match.group("nights"))
            unit_price = obj.total / Decimal(quantity * nights)
            night_label = "Night" if nights == 1 else "Nights"
            title = match.group("title")
            if title.startswith("Extra Bed for "):
                title = "Extra Bed"
            return (
                title,
                f"{quantity} x {nights} {night_label} x "
                f"{obj.invoice.currency} {unit_price:,.0f}",
            )
        return raw, None

    def get_title(self, obj):
        return self._display_parts(obj)[0]

    def get_description(self, obj):
        return self._display_parts(obj)[1]

    def get_quantity(self, obj):
        return str(int(obj.quantity))

    class Meta:
        model = InvoiceLine
        fields = [
            "id", "title", "description", "quantity", "unit_price", "total",
            "metadata", "created_at",
        ]


class InvoiceSerializer(serializers.ModelSerializer):
    coupon_discounts = serializers.SerializerMethodField()
    booking_code = serializers.CharField(source="booking.booking_code", read_only=True)
    lines = InvoiceLineSerializer(many=True, read_only=True)
    receipts = PaymentSerializer(many=True, read_only=True)
    paid_amount = serializers.DecimalField(max_digits=14, decimal_places=2, read_only=True)
    balance = serializers.DecimalField(max_digits=14, decimal_places=2, read_only=True)
    invoice_details = serializers.SerializerMethodField()
    charge_groups = serializers.SerializerMethodField()
    invoice_pdf_url = serializers.SerializerMethodField()
    payment_breakdown = serializers.SerializerMethodField()
    is_closed = serializers.SerializerMethodField()
    charge_snapshot = serializers.SerializerMethodField()
    subtotal = serializers.SerializerMethodField()
    latest_receipt_summary = serializers.SerializerMethodField()
    pending_charge_groups = serializers.SerializerMethodField()
    payment_summary = serializers.SerializerMethodField()

    def get_coupon_discounts(self, obj):
        if not obj.coupon_discount_amount:
            return []
        return obj.booking.coupon_discounts

    @staticmethod
    def _display_subtotal(obj):
        charge_total = sum(
            (
                line.total for line in obj.lines.all()
                if (line.metadata or {}).get("line_type", "other") not in {
                    "service_fee", "invoice_service_charge", "adjustment", "rounding",
                }
            ),
            Decimal("0"),
        )
        manual_adjustments = (
            (obj.charge_snapshot or {}).get("manual_adjustments") or {}
        )
        adjustment_amount = Decimal(str(
            manual_adjustments.get("adjustment_amount") or 0
        ))
        return charge_total - obj.discount_total + adjustment_amount

    @classmethod
    def get_subtotal(cls, obj):
        return cls._display_subtotal(obj)

    @staticmethod
    def get_charge_snapshot(obj):
        return decimalize_charge_snapshot(obj.charge_snapshot or {})

    @staticmethod
    def get_is_closed(obj):
        return obj.status in {Invoice.Status.PAID, Invoice.Status.VOID}

    @staticmethod
    def get_payment_breakdown(obj):
        breakdown = {
            "deposit_paid": Decimal("0"),
            "full_payment_paid": Decimal("0"),
            "balance_paid": Decimal("0"),
            "refunded_amount": Decimal("0"),
        }
        payments = list(obj.receipts.all())
        for payment in payments:
            breakdown["refunded_amount"] += payment.refunded_amount
            if payment.status not in {Payment.Status.PAID, Payment.Status.PARTIALLY_REFUNDED}:
                continue
            net_amount = payment.amount - payment.refunded_amount
            key = {
                Payment.Type.DEPOSIT: "deposit_paid",
                Payment.Type.FULL_PAYMENT: "full_payment_paid",
                Payment.Type.BALANCE: "balance_paid",
            }[payment.payment_type]
            breakdown[key] += net_amount
        return {
            **{key: f"{value:.2f}" for key, value in breakdown.items()},
            "paid_amount": f"{obj.paid_amount:.2f}",
            "amount_due": f"{obj.balance:.2f}",
            "payment_count": len(payments),
        }

    def get_invoice_pdf_url(self, obj):
        path = (
            f"/api/v1/public/bookings/{obj.booking.public_token}/"
            f"invoices/{obj.id}/pdf/"
        )
        request = self.context.get("request")
        return request.build_absolute_uri(path) if request else path

    @staticmethod
    def _latest_receipt(obj):
        payments = [
            payment for payment in obj.receipts.all()
            if payment.receipt_number and payment.status in {
                Payment.Status.PAID, Payment.Status.PARTIALLY_REFUNDED,
            }
        ]
        if not payments:
            return None
        return max(
            payments,
            key=lambda item: (
                item.paid_at or item.created_at, item.created_at, str(item.id),
            ),
        )

    def receipt_summary(self, payment):
        snapshot = payment.receipt_snapshot or {}
        invoice_snapshot = snapshot.get("invoice") or {}
        invoice_total = Decimal(str(invoice_snapshot.get("invoice_total") or 0))
        remaining_balance = Decimal(str(snapshot.get("remaining_balance") or 0))
        payment_amount = Decimal(str(snapshot.get("amount_paid") or payment.amount))
        total_paid = max(invoice_total - remaining_balance, Decimal("0"))
        receipt_url = PaymentSerializer(payment, context=self.context).data.get(
            "receipt_pdf_url"
        )
        return {
            "receipt_id": str(payment.id),
            "receipt_number": payment.receipt_number,
            "payment_status": payment.status,
            "is_reversed": payment.status == Payment.Status.REVERSED,
            "reversal": (payment.metadata or {}).get('pms_reversal'),
            "invoice_total_at_payment": invoice_total,
            "previously_paid": max(total_paid - payment_amount, Decimal("0")),
            "payment_amount": payment_amount,
            "total_paid_at_payment": total_paid,
            "remaining_balance": remaining_balance,
            "amount_due": remaining_balance,
            "paid_at": payment.paid_at or payment.created_at,
            "receipt_pdf_url": receipt_url,
        }

    def receipt_pending_charge_groups(self, payment, previous_receipt=None):
        groups = decimalize_charge_snapshot(dict((payment.receipt_snapshot or {}).get('pending_charge_groups') or {}))
        if (payment.invoice.charge_scope == Invoice.ChargeScope.PMS
                and payment.booking.source != Booking.Source.HOURLY
                and 'total_additional_charges' not in groups):
            # Adapt old frozen snapshots for display without rewriting their records.
            additional = Decimal(str(groups.get('grand_total') or 0))
            previous = Decimal(str((previous_receipt.receipt_snapshot or {}).get('remaining_balance') or 0)) if previous_receipt else Decimal('0')
            groups.update(total_additional_charges=additional, previous_balance=previous,
                          grand_total=additional + previous)
        if 'total_additional_charges' in groups:
            groups['grand_total'] = Decimal(str(groups.get('grand_total') or 0))
        return groups

    def get_latest_receipt_summary(self, obj):
        payment = self._latest_receipt(obj)
        if not payment:
            return None
        return self.receipt_summary(payment)

    @staticmethod
    def _pending_line_key(item):
        metadata = item.get("metadata") or {}
        line_type = item.get("line_type") or metadata.get("line_type", "other")
        canonical_line_type = (
            "meal_plan" if line_type in {"meal_plan", "breakfast"} else line_type
        )
        # BookingRoom rows may be recreated by check-in-form updates. Use
        # catalog identifiers, not transient booking_room ids, so an unchanged
        # room/meal line does not appear once as a removal and once as an add.
        identifier_keys = {
            "room": ("core_room_type_id", "room_type_id"),
            "extra_bed": ("core_room_type_id", "room_type_id"),
            # Older receipt snapshots may not contain core_meal_plan_id, while
            # current breakfast lines do. meal_plan_id is shared by both the
            # generic meal-plan and breakfast representations.
            "meal_plan": ("meal_plan_id", "core_meal_plan_id"),
        }.get(canonical_line_type, ("add_on_id", "meal_plan_id"))
        identifier = next(
            (
                (key, metadata.get(key))
                for key in identifier_keys
                if metadata.get(key) is not None
            ),
            None,
        )
        # Catalog-backed lines can be renamed without becoming new charges.
        # Free-form/manual lines still use their description as identity.
        description = "" if identifier else str(
            item.get("description") or ""
        ).strip().casefold()
        return (
            canonical_line_type,
            description,
            json.dumps(identifier, sort_keys=True),
        )

    @staticmethod
    def _pending_rule_deltas(current, previous):
        def rule_key(item):
            return (
                str(item.get("title") or "").strip().casefold(),
                item.get("charge_kind"), item.get("mode"),
            )

        previous_amounts = {
            rule_key(item): Decimal(str(item.get("amount") or 0))
            for item in previous
        }
        rows = []
        for item in current:
            delta = (
                Decimal(str(item.get("amount") or 0))
                - previous_amounts.pop(rule_key(item), Decimal("0"))
            )
            if delta:
                row = decimalize_charge_snapshot(dict(item))
                row["amount"] = delta
                rows.append(row)
        for key, amount in previous_amounts.items():
            if amount:
                rows.append({
                    "title": key[0], "charge_kind": key[1],
                    "mode": key[2], "amount": -amount,
                })
        return rows

    def get_pending_charge_groups(self, obj):
        payment = self._latest_receipt(obj)
        receipt_snapshot = payment.receipt_snapshot if payment else {}
        previous_invoice = (receipt_snapshot or {}).get("invoice") or {}
        previous_lines = previous_invoice.get("lines") or []

        current_by_key = {}
        current_examples = {}
        for line in obj.lines.all():
            metadata = line.metadata or {}
            line_type = metadata.get("line_type", "other")
            if line_type in {"service_fee", "invoice_service_charge", "adjustment", "rounding"}:
                continue
            raw = {
                "description": line.description,
                "line_type": line_type,
                "metadata": metadata,
            }
            key = self._pending_line_key(raw)
            current_by_key[key] = current_by_key.get(key, Decimal("0")) + line.total
            current_examples[key] = line

        previous_by_key = {}
        previous_examples = {}
        for line in previous_lines:
            if line.get("line_type", "other") in {
                "service_fee", "invoice_service_charge", "adjustment", "rounding",
            }:
                continue
            key = self._pending_line_key(line)
            previous_by_key[key] = (
                previous_by_key.get(key, Decimal("0"))
                + Decimal(str(line.get("total") or 0))
            )
            previous_examples[key] = line

        grouped = {
            "room_charges": [], "meal_plans": [],
            "other_services": [], "manual_charges": [],
        }
        credit_candidates = []
        for key in set(current_by_key) | set(previous_by_key):
            delta = current_by_key.get(key, Decimal("0")) - previous_by_key.get(
                key, Decimal("0")
            )
            if not delta:
                continue
            line_type = key[0]
            current_line = current_examples.get(key)
            if current_line:
                title, description = InvoiceLineSerializer._display_parts(current_line)
                metadata = current_line.metadata or {}
            else:
                previous_line = previous_examples[key]
                metadata = previous_line.get("metadata") or {}
                title = metadata.get("display_title")
                description = (
                    metadata.get("display_description")
                    or previous_line.get("description")
                    or "Removed charge"
                )
                if key[0] != "manual_charge" and not title:
                    title, description = description, None
            if delta < 0:
                credit_candidates.append({
                    "title": title,
                    "description": description,
                    "amount": -delta,
                    "source_type": key[0],
                    "metadata": metadata,
                })
                continue
            row = {
                "title": title,
                "description": description,
                "quantity": "1",
                "unit_price": delta,
                "total": delta,
                "metadata": metadata,
            }
            if line_type in {"room", "extra_bed"}:
                grouped["room_charges"].append(row)
            elif line_type in {"meal_plan", "breakfast"}:
                grouped["meal_plans"].append(row)
            elif line_type == "manual_charge":
                grouped["manual_charges"].append(row)
            else:
                grouped["other_services"].append(row)

        def line_group(lines):
            return {
                "lines": lines,
                "total": sum((item["total"] for item in lines), Decimal("0")),
            }

        room_group = line_group(grouped["room_charges"])
        meal_group = line_group(grouped["meal_plans"])
        other_group = line_group(grouped["other_services"])
        manual_group = line_group(grouped["manual_charges"])
        additional_lines = (
            grouped["meal_plans"] + grouped["other_services"]
            + grouped["manual_charges"]
        )
        additional_group = line_group(additional_lines)

        current_snapshot = obj.charge_snapshot or {}
        current_manual = current_snapshot.get("manual_adjustments") or {}
        current_manual_input = current_manual.get("input") or {}
        previous_manual = previous_invoice.get("manual_adjustments") or {}
        previous_manual_input = previous_manual.get("input") or {}

        current_discount = Decimal(str(obj.discount_total or 0))
        previous_discount = Decimal(str(previous_invoice.get("discount_total") or 0))
        discount_delta = current_discount - previous_discount
        discount_input = (
            current_manual_input.get("discount")
            or previous_manual_input.get("discount")
            or {}
        )
        discount_group = None
        if discount_delta:
            discount_group = {
                "mode": discount_input.get("mode"),
                "value": Decimal(str(discount_input.get("value") or 0)),
                "amount": abs(discount_delta),
                "change": "increased" if discount_delta > 0 else "decreased",
            }

        current_adjustment = sum(
            (
                line.total for line in obj.lines.all()
                if (line.metadata or {}).get("line_type") == "adjustment"
            ),
            Decimal("0"),
        )
        previous_adjustment_lines = [
            line for line in previous_lines
            if line.get("line_type") == "adjustment"
        ]
        previous_adjustment = sum(
            (Decimal(str(line.get("total") or 0)) for line in previous_adjustment_lines),
            Decimal("0"),
        )
        adjustment_delta = current_adjustment - previous_adjustment
        adjustment_input = (
            current_manual_input.get("adjustment")
            or previous_manual_input.get("adjustment")
            or {}
        )
        adjustment_group = None
        if adjustment_delta:
            adjustment_group = {
                "operation": adjustment_input.get("operation"),
                "mode": adjustment_input.get("mode"),
                "value": Decimal(str(adjustment_input.get("value") or 0)),
                "description": (
                    adjustment_input.get("description") or "Adjustment"
                ),
                "amount": abs(adjustment_delta),
                "change": "increased" if adjustment_delta > 0 else "decreased",
            }

        if discount_delta > 0:
            credit_candidates.append({
                "title": "Discount",
                "description": None,
                "amount": discount_delta,
                "source_type": "discount",
                "metadata": {},
            })
        if adjustment_delta < 0:
            credit_candidates.append({
                "title": adjustment_group["description"],
                "description": None,
                "amount": -adjustment_delta,
                "source_type": "adjustment",
                "metadata": {},
            })

        previous_service_rules = [
            dict(item) for item in previous_invoice.get("service_charges", [])
        ]
        previous_service_amounts = {}
        for line in previous_lines:
            if line.get("line_type") != "invoice_service_charge":
                continue
            charge_index = (line.get("metadata") or {}).get("charge_index")
            if isinstance(charge_index, int):
                previous_service_amounts[charge_index] = (
                    previous_service_amounts.get(charge_index, Decimal("0"))
                    + Decimal(str(line.get("total") or 0))
                )
        for index, item in enumerate(previous_service_rules):
            if index in previous_service_amounts:
                item["amount"] = str(previous_service_amounts[index])

        previous_tax_rules = [
            dict(item) for item in previous_invoice.get("tax_charges", [])
        ]
        previous_tax_total = Decimal(str(previous_invoice.get("tax_total") or 0))
        detailed_tax_total = sum(
            (Decimal(str(item.get("amount") or 0)) for item in previous_tax_rules),
            Decimal("0"),
        )
        # Older receipts could freeze the correct tax_total while retaining
        # stale per-rule amounts. Rebuild percentage rows from the frozen
        # pre-charge subtotal so pending tax shows only the real difference.
        if previous_tax_rules and detailed_tax_total != previous_tax_total:
            previous_base = Decimal(str(previous_invoice.get("subtotal") or 0))
            for item in previous_tax_rules:
                if item.get("mode") == "percentage":
                    item["amount"] = str(
                        (previous_base * Decimal(str(item.get("value") or 0)) / 100)
                        .quantize(Decimal("0.01"))
                    )
        service_deltas = self._pending_rule_deltas(
            current_snapshot.get("service_charges", []),
            previous_service_rules,
        )
        tax_deltas = self._pending_rule_deltas(
            current_snapshot.get("taxes", []),
            previous_tax_rules,
        )
        service_lines = [item for item in service_deltas if item["amount"] > 0]
        tax_lines = [item for item in tax_deltas if item["amount"] > 0]
        credit_candidates.extend({
            "title": item.get("title") or "Service charge credit",
            "description": None,
            "amount": -item["amount"],
            "source_type": "service_charge",
            "metadata": {},
        } for item in service_deltas if item["amount"] < 0)
        credit_candidates.extend({
            "title": item.get("title") or "Tax credit",
            "description": None,
            "amount": -item["amount"],
            "source_type": "tax",
            "metadata": {},
        } for item in tax_deltas if item["amount"] < 0)

        previous_total = Decimal(str(previous_invoice.get("invoice_total") or 0))
        invoice_delta = obj.total - previous_total
        positive_total = (
            room_group["total"] + additional_group["total"]
            + max(-discount_delta, Decimal("0"))
            + max(adjustment_delta, Decimal("0"))
            + sum((item["amount"] for item in service_lines), Decimal("0"))
            + sum((item["amount"] for item in tax_lines), Decimal("0"))
        )
        if invoice_delta > positive_total:
            residual = invoice_delta - positive_total
            residual_line = {
                "title": "Invoice recalculation",
                "description": None,
                "quantity": "1",
                "unit_price": residual,
                "total": residual,
                "metadata": {"line_type": "invoice_recalculation"},
            }
            grouped["other_services"].append(residual_line)
            other_group = line_group(grouped["other_services"])
            additional_lines = (
                grouped["meal_plans"] + grouped["other_services"]
                + grouped["manual_charges"]
            )
            additional_group = line_group(additional_lines)
            positive_total += residual

        # Keep additions and removals gross in the response.  For example,
        # adding a 10,000 manual charge while removing a 15,000 meal plan is
        # +10,000 pending charges and +15,000 credits (net -5,000), not zero
        # pending charges and a 5,000 credit.
        structural_credit_total = sum(
            (
                item["amount"] for item in credit_candidates
                if item.get("source_type") not in {"discount", "adjustment"}
            ),
            Decimal("0"),
        )
        credit_total = max(
            structural_credit_total,
            -invoice_delta,
            Decimal("0"),
        )
        gross_additions_total = max(invoice_delta + credit_total, Decimal("0"))
        credit_lines = []
        remaining_credit = credit_total
        for candidate in credit_candidates:
            if remaining_credit <= 0:
                break
            applied_amount = min(candidate["amount"], remaining_credit)
            if applied_amount:
                credit_lines.append({**candidate, "amount": applied_amount})
                remaining_credit -= applied_amount
        if remaining_credit:
            credit_lines.append({
                "title": "Invoice recalculation credit",
                "description": None,
                "amount": remaining_credit,
                "source_type": "invoice_recalculation",
                "metadata": {},
            })
        total_charges = room_group["total"] + additional_group["total"]
        subtotal = max(
            total_charges + adjustment_delta - discount_delta,
            Decimal("0"),
        )
        result = {
            "room_charges": room_group,
            "additional_charges": {
                "meal_plans": meal_group,
                "other_services": other_group,
                "manual_charges": manual_group,
                "lines": additional_group["lines"],
                "total": additional_group["total"],
            },
            "discount": discount_group,
            "adjustment": adjustment_group,
            "service_charges": {
                "lines": service_lines,
                "total": sum(
                    (item["amount"] for item in service_lines), Decimal("0")
                ),
            },
            "taxes": {
                "lines": tax_lines,
                "total": sum((item["amount"] for item in tax_lines), Decimal("0")),
            },
            "credits": {
                "lines": credit_lines,
                "total": credit_total,
            },
            "total_charges": total_charges,
            "subtotal": subtotal,
            # Total of the new charge section before separately displayed
            # removed-charge credits are applied.
            "grand_total": gross_additions_total,
        }

        if obj.charge_scope == Invoice.ChargeScope.PMS and obj.booking.source != Booking.Source.HOURLY:
            previous_balance = Decimal(str((receipt_snapshot or {}).get('remaining_balance') or 0))
            result.update({
                'total_additional_charges': gross_additions_total,
                'previous_balance': previous_balance,
                'grand_total': gross_additions_total + previous_balance,
            })
        return result

    def get_payment_summary(self, obj):
        latest = self.get_latest_receipt_summary(obj)
        previous_balance = (
            latest["remaining_balance"] if latest else Decimal("0")
        )
        pending_groups = self.get_pending_charge_groups(obj)
        return {
            "previous_balance": previous_balance,
            "pending_charges_total": pending_groups.get("total_additional_charges", pending_groups["grand_total"]),
            "credit_adjustments_total": pending_groups["credits"]["total"],
            "amount_paid": obj.paid_amount,
            "amount_due": obj.balance,
        }

    def get_charge_groups(self, obj):
        room_lines = []
        meal_plan_lines = []
        other_service_lines = []
        manual_charge_lines = []
        for line in obj.lines.all():
            line_type = (line.metadata or {}).get("line_type", "other")
            if line_type in {"room", "extra_bed"}:
                room_lines.append(line)
            elif line_type in {"meal_plan", "breakfast"}:
                meal_plan_lines.append(line)
            elif line_type == "manual_charge":
                manual_charge_lines.append(line)
            elif line_type not in {
                "service_fee", "invoice_service_charge", "adjustment", "rounding",
            }:
                other_service_lines.append(line)

        def line_group(lines):
            total = sum((line.total for line in lines), Decimal("0"))
            return {
                "lines": InvoiceLineSerializer(lines, many=True).data,
                "total": total,
            }

        def decimal_value(value):
            return Decimal(str(value or 0)).quantize(Decimal("0.01"))

        def decimal_charge_rule(item):
            normalized = dict(item)
            if "value" in normalized:
                normalized["value"] = decimal_value(normalized["value"])
            if "amount" in normalized:
                normalized["amount"] = decimal_value(normalized["amount"])
            return normalized

        room_group = line_group(room_lines)
        meal_plan_group = line_group(meal_plan_lines)
        other_service_group = line_group(other_service_lines)
        manual_charge_group = line_group(manual_charge_lines)
        additional_lines = (
            meal_plan_lines + other_service_lines + manual_charge_lines
        )
        additional_group = line_group(additional_lines)

        snapshot = obj.charge_snapshot or {}
        manual_adjustments = snapshot.get("manual_adjustments") or {}
        manual_input = manual_adjustments.get("input") or {}

        discount_input = manual_input.get("discount")
        discount = None
        if discount_input:
            discount = {
                "mode": discount_input.get("mode"),
                "value": decimal_value(discount_input.get("value")),
                "amount": decimal_value(manual_adjustments.get("discount_amount")),
            }

        adjustment_input = manual_input.get("adjustment")
        adjustment = None
        if adjustment_input:
            adjustment = {
                "operation": adjustment_input.get("operation"),
                "mode": adjustment_input.get("mode"),
                "value": decimal_value(adjustment_input.get("value")),
                "description": adjustment_input.get("description") or "Adjustment",
                "amount": decimal_value(manual_adjustments.get("adjustment_amount")),
            }

        service_charge_lines = [
            decimal_charge_rule(item)
            for item in snapshot.get("service_charges", [])
        ]
        service_charge_total = sum(
            (Decimal(str(item.get("amount") or 0)) for item in service_charge_lines),
            Decimal("0"),
        )
        service_charges = {
            "lines": service_charge_lines,
            "total": service_charge_total,
        }

        configured_tax_lines = [
            decimal_charge_rule(item)
            for item in snapshot.get("taxes", []) if not item.get("manual")
        ]
        manual_tax_lines = [
            decimal_charge_rule(item)
            for item in snapshot.get("taxes", []) if item.get("manual")
        ]
        tax_lines = configured_tax_lines + manual_tax_lines
        taxes = {
            "configured_taxes": configured_tax_lines,
            "manual_taxes": manual_tax_lines,
            # Configured rules first, manually entered tax rows last.
            "lines": tax_lines,
            "total": sum(
                (Decimal(str(item.get("amount") or 0)) for item in tax_lines),
                Decimal("0"),
            ),
        }

        room_total = room_group["total"]
        additional_total = additional_group["total"]
        display_subtotal = (
            room_total + additional_total - obj.discount_total
            + Decimal(str(manual_adjustments.get("adjustment_amount") or 0))
        )
        return {
            "room_charges": room_group,
            "additional_charges": {
                "meal_plans": meal_plan_group,
                "other_services": other_service_group,
                "manual_charges": manual_charge_group,
                # Meal plans, other services, then manual rows for display.
                "lines": additional_group["lines"],
                "total": additional_group["total"],
            },
            "discount": discount,
            "adjustment": adjustment,
            "service_charges": service_charges,
            "taxes": taxes,
            "charges_total": room_total + additional_total,
            "subtotal": display_subtotal,
        }

    def get_invoice_details(self, obj):
        booking = obj.booking
        primary_guest = booking.guests.filter(is_primary=True).first()

        def money(value):
            return f"{Decimal(value):.2f}"

        line_totals = {}
        for line in obj.lines.all():
            line_type = (line.metadata or {}).get("line_type", "other")
            line_totals[line_type] = line_totals.get(line_type, Decimal("0")) + line.total
        room_charge_total = line_totals.get("room", Decimal("0")) + line_totals.get("extra_bed", Decimal("0"))
        additional_charge_total = sum(
            (
                amount for line_type, amount in line_totals.items()
                if line_type not in {
                    "room", "extra_bed", "service_fee",
                    "invoice_service_charge", "adjustment",
                }
            ),
            Decimal("0"),
        )
        deposit_amount = sum(
            (
                payment.amount - payment.refunded_amount
                for payment in obj.receipts.all()
                if payment.payment_type == Payment.Type.DEPOSIT
                and payment.status in {Payment.Status.PAID, Payment.Status.PARTIALLY_REFUNDED}
            ),
            Decimal("0"),
        )
        details = {
            "booking_code": booking.booking_code,
            "hotel": {
                "name": booking.hotel.name,
                "address": booking.hotel.address,
                "phone": booking.hotel.phone,
            },
            "guest_name": primary_guest.name if primary_guest else booking.contact_name,
            "contact_number": (primary_guest.phone if primary_guest and primary_guest.phone else booking.contact_phone),
            "check_in": booking.check_in,
            "check_out": booking.check_out,
            "check_in_time": booking.hotel.check_in_time,
            "check_out_time": booking.hotel.check_out_time,
            "room_charge_total": money(room_charge_total),
            "additional_charge_total": money(additional_charge_total),
            "charge_groups": self.get_charge_groups(obj),
            "charges_total": money(room_charge_total + additional_charge_total),
            "service_fee_total": money(
                line_totals.get("service_fee", Decimal("0"))
                + line_totals.get("invoice_service_charge", Decimal("0"))
            ),
            "subtotal": money(self._display_subtotal(obj)),
            "tax_total": money(obj.tax_total),
            "tax_charges": decimalize_charge_snapshot(
                (obj.charge_snapshot or {}).get("taxes", [])
            ),
            "discount_total": money(obj.discount_total),
            "grand_total": money(obj.total + obj.coupon_discount_amount),
            "deposit_amount": money(deposit_amount),
            "amount_paid": money(obj.paid_amount),
            "amount_due": money(obj.balance),
            "refund_policy": booking.cancellation_policy_snapshot,
        }

        if booking.source == Booking.Source.HOURLY:
            stay = booking.hourly_stay
            from zoneinfo import ZoneInfo
            local_start = stay.start_at.astimezone(ZoneInfo(booking.hotel.timezone))
            local_end = stay.end_at.astimezone(ZoneInfo(booking.hotel.timezone))
            details.update(check_in=local_start.date(), check_out=local_end.date(),
                check_in_time=local_start.time(), check_out_time=local_end.time(),
                stay_type=stay.rate_snapshot['rate_type'], start_at=stay.start_at, end_at=stay.end_at,
                duration_hours=(stay.end_at-stay.start_at).total_seconds()/3600,
                room_count=stay.quantity,
                rooms=stay.rate_snapshot.get('rooms') or [dict(stay.rate_snapshot, rooms=None)])
        return details

    class Meta:
        model = Invoice
        fields = "__all__"


class InvoiceLineCreateSerializer(serializers.Serializer):
    description = serializers.CharField(max_length=255)
    quantity = serializers.DecimalField(max_digits=10, decimal_places=2, min_value=Decimal("0.01"), default=Decimal("1"))
    unit_price = serializers.DecimalField(max_digits=14, decimal_places=2, min_value=Decimal("0"))
    metadata = serializers.JSONField(required=False, default=dict)


class InvoiceCreateSerializer(serializers.Serializer):
    invoice_type = serializers.ChoiceField(choices=Invoice.Type.choices)
    lines = InvoiceLineCreateSerializer(many=True, allow_empty=False)
    discount_total = serializers.DecimalField(max_digits=14, decimal_places=2, min_value=Decimal("0"), default=Decimal("0"))
    note = serializers.CharField(required=False, allow_blank=True, default="")


class BookingSerializer(serializers.ModelSerializer):
    hotel_ota_status_label = serializers.CharField(source="get_hotel_ota_status_display", read_only=True)
    coupon_discounts = serializers.JSONField(read_only=True)
    grand_total = serializers.DecimalField(
        source="price_before_coupon", max_digits=14, decimal_places=2, read_only=True,
    )
    total = serializers.DecimalField(
        source="grand_total", max_digits=14, decimal_places=2, read_only=True,
    )
    booking_code = serializers.CharField(read_only=True)
    room_charge_total = serializers.SerializerMethodField()
    breakfast_total = serializers.SerializerMethodField()
    rooms = BookingRoomSerializer(many=True, read_only=True)
    guests = GuestSerializer(many=True, read_only=True)
    add_ons = BookingAddOnSerializer(many=True, read_only=True)
    payments = PaymentSerializer(many=True, read_only=True)
    invoices = InvoiceSerializer(many=True, read_only=True)
    core_business_id = serializers.IntegerField(source="hotel.core_business_id", read_only=True)
    hotel_name = serializers.CharField(source="hotel.name", read_only=True)
    nights = serializers.IntegerField(read_only=True)
    hotel_id = serializers.IntegerField(source='hotel.id')
    hotel = serializers.SerializerMethodField()
    hotel_cancellation_policy = serializers.SerializerMethodField()
    invoice_charge_snapshot = serializers.SerializerMethodField()

    @staticmethod
    def get_invoice_charge_snapshot(obj):
        return decimalize_charge_snapshot(obj.invoice_charge_snapshot or {})

    @staticmethod
    def get_room_charge_total(obj):
        total = Decimal("0")
        for room in obj.rooms.all():
            nights = list(room.nights.all())
            if nights:
                total += sum(
                    (night.unit_price * night.quantity for night in nights),
                    Decimal("0"),
                )
            else:
                # Legacy bookings may not have component-level nightly rows.
                total += max(room.total - room.breakfast_total, Decimal("0"))
        return total

    @staticmethod
    def get_breakfast_total(obj):
        return sum(
            (
                room.breakfast_total
                for room in obj.rooms.all()
                if (room.breakfast_snapshot or {}).get("selected")
            ),
            Decimal("0"),
        )

    def get_hotel(self, obj):
        print('a')
        snapshot = obj.hotel.core_snapshot or {}
        return {
            "name": obj.hotel.name,
            "phone": obj.hotel.phone,
            "email": snapshot.get("email") or "",
            "latitude": snapshot.get("latitude"),
            "longitude": snapshot.get("longitude"),
            "image": obj.hotel.cover_image_url,
            "address": obj.hotel.address,
            "check_in_time": (
                obj.hotel.check_in_time.isoformat() if obj.hotel.check_in_time else None
            ),
            "check_out_time": (
                obj.hotel.check_out_time.isoformat() if obj.hotel.check_out_time else None
            ),
        }

    def get_hotel_cancellation_policy(self, obj):
        policy = (obj.hotel.core_snapshot or {}).get("hotel_cancellation_policy")
        return normalize_cancellation_policy(policy)

    class Meta:
        model = Booking
        exclude = ["coupon_discount_amount", "coupon_discount_snapshot", "hidden_from_my_bookings"]
        read_only_fields = ["hotel_ota_status", "hotel_ota_note", "hotel_ota_inventory_released", "hotel_ota_status_updated_at"]


class BookingGuestTotalsSerializer(BookingSerializer):
    total_adults = serializers.SerializerMethodField()
    total_children = serializers.SerializerMethodField()

    @staticmethod
    def get_total_adults(obj):
        return sum(room.adults for room in obj.rooms.all())

    @staticmethod
    def get_total_children(obj):
        return sum(room.children for room in obj.rooms.all())


class BookingDetailSerializer(BookingGuestTotalsSerializer):
    check_in_date_status = serializers.SerializerMethodField()

    @staticmethod
    def get_check_in_date_status(obj):
        from booking.remittance_services import hotel_timezone
        today = timezone.localdate(timezone=hotel_timezone(obj.hotel))
        return ("upcoming" if today < obj.check_in
                else "past" if today >= obj.check_out else "active")

    rooms = BookingDetailRoomSerializer(many=True, read_only=True)
    invoice_adjustments = serializers.SerializerMethodField()

    @staticmethod
    def get_invoice_adjustments(obj):
        invoices = sorted(
            (
                invoice for invoice in obj.invoices.all()
                if invoice.charge_scope == Invoice.ChargeScope.PMS
                and (invoice.charge_snapshot or {}).get("manual_adjustments")
            ),
            key=lambda invoice: (invoice.issued_at, str(invoice.id)),
            reverse=True,
        )
        if not invoices:
            return {
                "charges": [],
                "discount": None,
                "adjustment": None,
                "taxes": [],
            }
        stored = (
            (invoices[0].charge_snapshot or {})
            .get("manual_adjustments", {})
            .get("input", {})
        )
        def visible_rows(items):
            return [
                item for item in items or []
                if str(item.get("description") or "").strip().casefold()
                not in {"", "null"}
            ]

        return decimalize_charge_snapshot({
            "charges": visible_rows(stored.get("charges")),
            "discount": stored.get("discount"),
            "adjustment": stored.get("adjustment"),
            "taxes": visible_rows(stored.get("taxes")),
        })


class BookingHistorySerializer(BookingGuestTotalsSerializer):
    rooms = BookingHistoryRoomSerializer(many=True, read_only=True)
    history_status = serializers.SerializerMethodField()

    def get_hotel(self, obj):
        hotel = super().get_hotel(obj)
        snapshot = obj.hotel.core_snapshot or {}
        subscription_tier = snapshot.get("subscription_tier") or snapshot.get("tier")
        if not subscription_tier:
            subscription_tier = next(
                (
                    (room.room_type_snapshot.get("business") or {}).get("tier")
                    for room in obj.rooms.all()
                    if (room.room_type_snapshot.get("business") or {}).get("tier")
                ),
                None,
            )
        subscription_tier = subscription_tier or "free"
        if subscription_tier not in {"free", "standard", "premium"}:
            subscription_tier = "free"
        cover_image_url = hotel.pop("image")
        hotel["cover_image_url"] = urlsplit(cover_image_url).path if cover_image_url else ""
        hotel["subscription_tier"] = subscription_tier
        return hotel

    @staticmethod
    def get_history_status(obj):
        today = timezone.localdate()
        if obj.status in {Booking.Status.CANCELED, Booking.Status.EXPIRED}:
            return "cancelled"
        if obj.status == Booking.Status.CHECKED_OUT or obj.check_out < today:
            return "completed"
        if (
            obj.status in {Booking.Status.CONFIRMED, Booking.Status.CHECKED_IN}
            and obj.check_in <= today < obj.check_out
        ):
            return "active"
        if obj.status == Booking.Status.CONFIRMED and obj.check_in > today:
            return "upcoming"
        if obj.status in Booking.PAYMENT_PENDING_STATUSES:
            return "pending"
        return obj.status


class SingleRoomCheckOutSerializer(serializers.Serializer):
    assignment_id = serializers.IntegerField(min_value=1)
        


class RequestedRoomPreferenceSerializer(serializers.Serializer):
    preference_standard = serializers.ChoiceField(
        choices=["twin_bed", "large_bed"],
        required=False,
    )
    core_bed_type_id = serializers.IntegerField(min_value=1, required=False)
    core_room_view_id = serializers.IntegerField(min_value=1, required=False)
    core_bath_type_id = serializers.IntegerField(min_value=1, required=False)
    smoking_type = serializers.ChoiceField(choices=["non_smoking", "smoking"], required=False)
    core_custom_option_value_ids = serializers.ListField(
        child=serializers.IntegerField(min_value=1),
        required=False,
        allow_empty=True,
    )


class RequestedRoomSerializer(serializers.Serializer):
    core_room_type_id = serializers.IntegerField(min_value=1)
    rate_plan_id = serializers.IntegerField(min_value=1)
    meal_plan_link_id = serializers.IntegerField(min_value=1, required=False, allow_null=True)
    meal_plan_id = serializers.IntegerField(min_value=1, required=False, allow_null=True)
    meal_plan_ids = serializers.ListField(
        child=serializers.IntegerField(min_value=1), required=False, allow_empty=True,
    )
    breakfast_selected = serializers.BooleanField(required=False, default=False)
    quantity = serializers.IntegerField(min_value=1, max_value=20)
    adults = serializers.IntegerField(min_value=1, max_value=100, required=False)
    children = serializers.IntegerField(min_value=0, max_value=100, required=False)
    extra_beds = serializers.IntegerField(min_value=0, max_value=20, default=0)
    preferences = RequestedRoomPreferenceSerializer(required=False, default=dict)

    def validate(self, attrs):
        selected_fields = sum(bool(attrs.get(field)) for field in (
            "meal_plan_id", "meal_plan_link_id", "meal_plan_ids",
        ))
        if selected_fields > 1:
            raise serializers.ValidationError({
                "meal_plan_ids": "Send only one of meal_plan_ids, meal_plan_id, or meal_plan_link_id."
            })
        meal_plan_ids = attrs.get("meal_plan_ids") or []
        if len(meal_plan_ids) != len(set(meal_plan_ids)):
            raise serializers.ValidationError({"meal_plan_ids": "Duplicate meal plans are not allowed."})
        return attrs


class RequestedGuestSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=255)
    phone = serializers.CharField(max_length=64, required=False, allow_blank=True)
    email = serializers.EmailField(required=False, allow_blank=True)
    nationality = serializers.CharField(max_length=100, required=False, allow_blank=True)
    nrc_number = serializers.CharField(max_length=100, required=False, allow_blank=True)
    passport_number = serializers.CharField(max_length=100, required=False, allow_blank=True)
    identity_type = serializers.CharField(max_length=50, required=False, allow_blank=True)
    identity_number = serializers.CharField(max_length=100, required=False, allow_blank=True)
    is_primary = serializers.BooleanField(default=False)


class GuestIdentityDocumentSerializer(serializers.ModelSerializer):
    file_url = serializers.SerializerMethodField()

    def get_file_url(self, obj):
        return obj.file.url if obj.file else None

    class Meta:
        model = GuestIdentityDocument
        fields = [
            "id", "guest", "document_type", "document_number", "file", "file_url",
            "is_verified", "verified_at", "verified_by_core_user_id", "uploaded_at",
        ]
        read_only_fields = ["id", "guest", "file_url", "is_verified", "verified_at", "verified_by_core_user_id", "uploaded_at"]
        extra_kwargs = {"file": {"write_only": True}}


class GuestIdentityDocumentUploadSerializer(serializers.Serializer):
    guest_id = serializers.IntegerField(min_value=1)
    document_type = serializers.ChoiceField(choices=GuestIdentityDocument.DocumentType.choices)
    document_number = serializers.CharField(max_length=100, required=False, allow_blank=True)
    file = serializers.FileField()


class AdminReservationRoomSerializer(RequestedRoomSerializer):
    physical_room_ids = serializers.ListField(
        child=serializers.IntegerField(min_value=1),
        required=False,
        default=list,
    )


class InitialPaymentSerializer(serializers.Serializer):
    payment_type = serializers.ChoiceField(
        choices=[Payment.Type.DEPOSIT, Payment.Type.FULL_PAYMENT],
        required=False,
    )
    provider = serializers.ChoiceField(choices=Payment.Provider.choices, default=Payment.Provider.CASH)
    provider_reference = serializers.CharField(max_length=255, required=False, allow_blank=True)
    status = serializers.ChoiceField(
        choices=[Payment.Status.PAID, Payment.Status.PENDING],
        default=Payment.Status.PAID,
    )
    amount = serializers.DecimalField(
        max_digits=14, decimal_places=2, min_value=Decimal("0.01"), required=False,
    )
    metadata = serializers.JSONField(required=False, default=dict)

    def validate(self, attrs):
        if "payment_type" not in attrs:
            attrs["payment_type"] = Payment.Type.DEPOSIT if "amount" in attrs else Payment.Type.FULL_PAYMENT
        if attrs["payment_type"] == Payment.Type.DEPOSIT and "amount" not in attrs:
            raise serializers.ValidationError({"amount": "Amount is required for a deposit."})
        if attrs["status"] == Payment.Status.PENDING and "amount" not in attrs:
            raise serializers.ValidationError({"amount": "Amount is required for a pending payment transaction."})
        return attrs


class CheckInGuestUpdateSerializer(serializers.Serializer):
    id = serializers.IntegerField(min_value=1, required=False)
    name = serializers.CharField(max_length=255)
    phone = serializers.CharField(max_length=64, required=False, allow_blank=True)
    email = serializers.EmailField(required=False, allow_blank=True)
    nationality = serializers.CharField(max_length=100, required=False, allow_blank=True)
    nrc_number = serializers.CharField(max_length=100, required=False, allow_blank=True)
    passport_number = serializers.CharField(max_length=100, required=False, allow_blank=True)
    identity_type = serializers.CharField(max_length=50, required=False, allow_blank=True)
    identity_number = serializers.CharField(max_length=100, required=False, allow_blank=True)
    is_primary = serializers.BooleanField(required=False)


class CheckInAddOnUpdateSerializer(serializers.Serializer):
    add_on_id = serializers.IntegerField(min_value=1)
    quantity = serializers.IntegerField(min_value=1, max_value=100, default=1)
    configuration = serializers.JSONField(required=False, default=dict)


class NonEmptyInvoiceDescriptionListSerializer(serializers.ListSerializer):
    """Drop blank manual rows before validating their remaining fields."""

    def to_internal_value(self, data):
        if isinstance(data, (list, tuple)):
            data = [
                item for item in data
                if isinstance(item, dict)
                and str(item.get("description") or "").strip().casefold()
                not in {"", "null"}
            ]
        return super().to_internal_value(data)


class ManualInvoiceAmountSerializer(serializers.Serializer):
    description = serializers.CharField(max_length=255)
    amount = serializers.DecimalField(
        max_digits=14, decimal_places=2, min_value=Decimal("0.01"),
    )

    class Meta:
        list_serializer_class = NonEmptyInvoiceDescriptionListSerializer


class ManualInvoiceDiscountSerializer(serializers.Serializer):
    mode = serializers.ChoiceField(choices=["percentage", "fixed"])
    value = serializers.DecimalField(
        max_digits=14, decimal_places=2, min_value=Decimal("0.01"),
    )

    def validate(self, attrs):
        if attrs["mode"] == "percentage" and attrs["value"] > 100:
            raise serializers.ValidationError({"value": "Percentage cannot exceed 100."})
        return attrs


class ManualInvoiceAdjustmentSerializer(ManualInvoiceDiscountSerializer):
    operation = serializers.ChoiceField(choices=["add", "subtract"])
    description = serializers.CharField(
        max_length=255, required=False, allow_blank=True, default="Adjustment",
    )


class CheckInInvoiceAdjustmentsSerializer(serializers.Serializer):
    charges = ManualInvoiceAmountSerializer(many=True, required=False, default=list)
    discount = ManualInvoiceDiscountSerializer(required=False, allow_null=True, default=None)
    adjustment = ManualInvoiceAdjustmentSerializer(required=False, allow_null=True, default=None)
    taxes = ManualInvoiceAmountSerializer(many=True, required=False, default=list)


class CheckInFormUpdateSerializer(serializers.Serializer):
    workflow = serializers.ChoiceField(
        choices=["direct_check_in", "reservation"],
        required=False,
        write_only=True,
    )
    physical_room_id = serializers.IntegerField(min_value=1, required=False)
    rate_plan_id = serializers.IntegerField(min_value=1, required=False)
    check_in = serializers.DateField(required=False)
    check_out = serializers.DateField(required=False)
    contact_name = serializers.CharField(max_length=255, required=False)
    contact_phone = serializers.CharField(max_length=64, required=False)
    contact_email = serializers.EmailField(required=False, allow_blank=True)
    guest_market = serializers.ChoiceField(choices=RatePlan.GuestMarket.choices, required=False)
    special_request = serializers.CharField(required=False, allow_blank=True)
    adults = serializers.IntegerField(min_value=1, required=False)
    children = serializers.IntegerField(min_value=0, required=False)
    extra_beds = serializers.IntegerField(min_value=0, required=False)
    rooms = AdminReservationRoomSerializer(many=True, required=False)
    add_ons = CheckInAddOnUpdateSerializer(many=True, required=False)
    guests = CheckInGuestUpdateSerializer(many=True, required=False)
    payment = InitialPaymentSerializer(required=False, allow_null=True)
    invoice_adjustments = CheckInInvoiceAdjustmentsSerializer(required=False)

    def validate(self, attrs):
        booking = self.context.get("booking")
        check_in = attrs.get("check_in", booking.check_in if booking else None)
        check_out = attrs.get("check_out", booking.check_out if booking else None)
        if check_in and check_out and check_out <= check_in:
            raise serializers.ValidationError({"check_out": "Must be after check_in."})
        if check_in and check_out and (check_out - check_in).days > 90:
            raise serializers.ValidationError({"check_out": "A stay cannot exceed 90 nights."})
        rooms = attrs.get("rooms") or []
        has_top_level_guest_counts = any(
            key in attrs for key in ["adults", "children"]
        )
        has_room_guest_counts = any(
            "adults" in room or "children" in room for room in rooms
        )
        if rooms and booking and booking.source == Booking.Source.OTA:
            # Nested rooms are authoritative during check-in. Some clients
            # still echo the first room's occupancy in the legacy top-level
            # fields, which must not replace the booking's total occupancy.
            attrs.pop("adults", None)
            attrs.pop("children", None)
        elif rooms and has_top_level_guest_counts and has_room_guest_counts:
            raise serializers.ValidationError({
                "rooms": "Send guest counts either inside rooms or as top-level fields, not both."
            })
        if rooms and "extra_beds" in attrs:
            raise serializers.ValidationError({
                "rooms": "Send extra_beds inside each room when rooms are provided."
            })
        if attrs.get("rooms") and any(key in attrs for key in ["physical_room_id", "rate_plan_id"]):
            raise serializers.ValidationError({
                "rooms": "Send room selection either inside rooms or as top-level fields, not both."
            })
        if booking and booking.rooms.count() != 1 and any(
            key in attrs for key in ["physical_room_id", "rate_plan_id", "extra_beds"]
        ):
            raise serializers.ValidationError({
                "rooms": "Top-level room fields can only be used for a single-room booking."
            })
        return attrs


class CheckInConfirmSerializer(serializers.Serializer):
    verification_confirmed = serializers.BooleanField()
    verification_note = serializers.CharField(required=False, allow_blank=True)


class RequestedAddOnSerializer(serializers.Serializer):
    add_on_id = serializers.IntegerField(min_value=1)
    quantity = serializers.IntegerField(min_value=1, max_value=100, default=1)
    configuration = serializers.JSONField(required=False, default=dict)


class BookingCreateSerializer(serializers.Serializer):
    coupon_id = serializers.UUIDField(required=False)
    coupon_code = serializers.CharField(required=False, max_length=32)
    coupon_ids = serializers.ListField(child=serializers.UUIDField(), required=False, max_length=100)
    coupon_codes = serializers.ListField(
        child=serializers.CharField(max_length=32), required=False, max_length=100,
    )
    core_business_id = serializers.IntegerField(min_value=1)
    core_customer_user_id = serializers.IntegerField(min_value=1, required=False, allow_null=True)
    check_in = serializers.DateField()
    check_out = serializers.DateField()
    contact_name = serializers.CharField(max_length=255)
    contact_phone = serializers.CharField(max_length=64)
    contact_email = serializers.EmailField(required=False, allow_blank=True)
    guest_market = serializers.ChoiceField(choices=RatePlan.GuestMarket.choices, default=RatePlan.GuestMarket.LOCAL)
    adults = serializers.IntegerField(min_value=1, max_value=100, required=False)
    children = serializers.IntegerField(min_value=0, max_value=100, required=False)
    special_request = serializers.CharField(required=False, allow_blank=True)
    rooms = RequestedRoomSerializer(many=True, allow_empty=False)
    guests = RequestedGuestSerializer(many=True, required=False)
    add_ons = RequestedAddOnSerializer(many=True, required=False)

    def validate(self, attrs):
        if attrs["check_out"] <= attrs["check_in"]:
            raise serializers.ValidationError({"check_out": "Must be after check_in."})
        if (attrs["check_out"] - attrs["check_in"]).days > 90:
            raise serializers.ValidationError({"check_out": "A stay cannot exceed 90 nights."})
        has_common_guests = "adults" in attrs or "children" in attrs
        has_room_guests = any(
            "adults" in room or "children" in room for room in attrs["rooms"]
        )
        if has_common_guests and has_room_guests:
            raise serializers.ValidationError({
                "rooms": "Send adults and children at booking level or room level, not both."
            })
        return attrs


class AdminReservationCreateSerializer(BookingCreateSerializer):
    source = serializers.ChoiceField(
        # Accept legacy client values, but persist every hotel-side booking as PMS.
        choices=["pms", "phone", "walk_in"],
        default=Booking.Source.PMS,
    )
    source_name = serializers.CharField(max_length=120, required=False, allow_blank=True)
    rooms = AdminReservationRoomSerializer(many=True, allow_empty=False)
    payment = InitialPaymentSerializer(required=False, allow_null=True)
    invoice_adjustments = CheckInInvoiceAdjustmentsSerializer(required=False)
    # Backward compatibility for clients already sending the old field.
    deposit = InitialPaymentSerializer(required=False, allow_null=True, write_only=True)

    def validate(self, attrs):
        attrs = super().validate(attrs)
        attrs["source"] = Booking.Source.PMS
        if attrs.get("payment") and attrs.get("deposit"):
            raise serializers.ValidationError({"payment": "Send either payment or legacy deposit, not both."})
        legacy_deposit = attrs.pop("deposit", None)
        if legacy_deposit:
            attrs["payment"] = {**legacy_deposit, "payment_type": Payment.Type.DEPOSIT}
        return attrs


class PMSAvailableRoomSearchSerializer(serializers.Serializer):
    check_in = serializers.DateField()
    check_out = serializers.DateField()
    adults = serializers.IntegerField(min_value=1, default=1)
    children = serializers.IntegerField(min_value=0, default=0)
    guest_market = serializers.ChoiceField(
        choices=RatePlan.GuestMarket.choices,
        default=RatePlan.GuestMarket.LOCAL,
    )
    workflow = serializers.ChoiceField(
        choices=[("reserve", "Reserve"), ("check_in", "Immediate check-in")],
        default="reserve",
    )
    selected_room_ids = serializers.CharField(required=False, allow_blank=True, default="")
    current_room_id = serializers.IntegerField(min_value=1, required=False)
    current_rate_plan_id = serializers.IntegerField(min_value=1, required=False)

    @staticmethod
    def _parse_room_ids(raw_value):
        if not raw_value:
            return []
        if isinstance(raw_value, (list, tuple)):
            values = raw_value
        else:
            raw_value = str(raw_value).strip()
            if raw_value.startswith("["):
                try:
                    values = json.loads(raw_value)
                except (TypeError, ValueError):
                    raise serializers.ValidationError("Use comma-separated IDs or a JSON array.")
            else:
                values = [item.strip() for item in raw_value.split(",") if item.strip()]
        try:
            room_ids = [int(item) for item in values]
        except (TypeError, ValueError):
            raise serializers.ValidationError("Every selected room ID must be an integer.")
        if any(room_id <= 0 for room_id in room_ids):
            raise serializers.ValidationError("Every selected room ID must be positive.")
        if len(room_ids) != len(set(room_ids)):
            raise serializers.ValidationError("Duplicate selected room IDs are not allowed.")
        return room_ids

    def validate_selected_room_ids(self, value):
        return self._parse_room_ids(value)

    def validate(self, attrs):
        if attrs["check_out"] <= attrs["check_in"]:
            raise serializers.ValidationError({"check_out": "Must be after check_in."})
        if (attrs["check_out"] - attrs["check_in"]).days > 90:
            raise serializers.ValidationError({"check_out": "A stay cannot exceed 90 nights."})
        return attrs


class BookingEstimateSerializer(serializers.Serializer):
    coupon_id = serializers.UUIDField(required=False)
    coupon_code = serializers.CharField(required=False, max_length=32)
    coupon_ids = serializers.ListField(child=serializers.UUIDField(), required=False, max_length=100)
    coupon_codes = serializers.ListField(
        child=serializers.CharField(max_length=32), required=False, max_length=100,
    )
    core_business_id = serializers.IntegerField(min_value=1)
    check_in = serializers.DateField()
    check_out = serializers.DateField()
    guest_market = serializers.ChoiceField(choices=RatePlan.GuestMarket.choices, default=RatePlan.GuestMarket.LOCAL)
    adults = serializers.IntegerField(min_value=1, max_value=100, required=False)
    children = serializers.IntegerField(min_value=0, max_value=100, required=False)
    rooms = RequestedRoomSerializer(many=True, allow_empty=False)
    add_ons = RequestedAddOnSerializer(many=True, required=False)
    guests = RequestedGuestSerializer(many=True, required=False, default=list)

    def validate(self, attrs):
        if attrs["check_out"] <= attrs["check_in"]:
            raise serializers.ValidationError({"check_out": "Must be after check_in."})
        if (attrs["check_out"] - attrs["check_in"]).days > 90:
            raise serializers.ValidationError({"check_out": "A stay cannot exceed 90 nights."})
        has_common_guests = "adults" in attrs or "children" in attrs
        has_room_guests = any(
            "adults" in room or "children" in room for room in attrs["rooms"]
        )
        if has_common_guests and has_room_guests:
            raise serializers.ValidationError({
                "rooms": "Send adults and children at booking level or room level, not both."
            })
        return attrs


class WalkInPaymentSerializer(InitialPaymentSerializer):
    pass


class WalkInRoomSerializer(serializers.Serializer):
    physical_room_id = serializers.IntegerField(min_value=1)
    rate_plan_id = serializers.IntegerField(min_value=1, required=False, allow_null=True)
    meal_plan_link_id = serializers.IntegerField(min_value=1, required=False, allow_null=True)
    meal_plan_id = serializers.IntegerField(min_value=1, required=False, allow_null=True)
    meal_plan_ids = serializers.ListField(
        child=serializers.IntegerField(min_value=1), required=False, allow_empty=True,
    )
    breakfast_selected = serializers.BooleanField(required=False, default=False)
    adults = serializers.IntegerField(min_value=1, max_value=100, default=1)
    children = serializers.IntegerField(min_value=0, max_value=100, default=0)
    extra_beds = serializers.IntegerField(min_value=0, max_value=20, default=0)
    preferences = RequestedRoomPreferenceSerializer(required=False, default=dict)

    def validate(self, attrs):
        if sum(bool(attrs.get(field)) for field in (
            "meal_plan_id", "meal_plan_link_id", "meal_plan_ids",
        )) > 1:
            raise serializers.ValidationError({
                "meal_plan_ids": "Send only one of meal_plan_ids, meal_plan_id, or meal_plan_link_id."
            })
        meal_plan_ids = attrs.get("meal_plan_ids") or []
        if len(meal_plan_ids) != len(set(meal_plan_ids)):
            raise serializers.ValidationError({"meal_plan_ids": "Duplicate meal plans are not allowed."})
        return attrs


class WalkInBookingCreateSerializer(serializers.Serializer):
    workflow = serializers.ChoiceField(
        choices=["direct_check_in", "reservation"],
        default="reservation",
        write_only=True,
    )
    physical_room_id = serializers.IntegerField(min_value=1, required=False)
    rate_plan_id = serializers.IntegerField(min_value=1, required=False, allow_null=True)
    meal_plan_link_id = serializers.IntegerField(min_value=1, required=False, allow_null=True)
    meal_plan_id = serializers.IntegerField(min_value=1, required=False, allow_null=True)
    meal_plan_ids = serializers.ListField(
        child=serializers.IntegerField(min_value=1), required=False, allow_empty=True,
    )
    breakfast_selected = serializers.BooleanField(required=False, default=False)
    core_customer_user_id = serializers.IntegerField(min_value=1, required=False, allow_null=True)
    check_in = serializers.DateField()
    check_out = serializers.DateField()
    contact_name = serializers.CharField(max_length=255)
    contact_phone = serializers.CharField(max_length=64)
    contact_email = serializers.EmailField(required=False, allow_blank=True)
    guest_market = serializers.ChoiceField(choices=RatePlan.GuestMarket.choices, default=RatePlan.GuestMarket.LOCAL)
    adults = serializers.IntegerField(min_value=1, max_value=100, default=1)
    children = serializers.IntegerField(min_value=0, max_value=100, default=0)
    extra_beds = serializers.IntegerField(min_value=0, max_value=20, default=0)
    add_ons = RequestedAddOnSerializer(many=True, required=False)
    preferences = RequestedRoomPreferenceSerializer(required=False, default=dict)
    guests = RequestedGuestSerializer(many=True, allow_empty=False)
    special_request = serializers.CharField(required=False, allow_blank=True)
    payment = WalkInPaymentSerializer(required=False, allow_null=True)
    rooms = WalkInRoomSerializer(many=True, required=False, allow_empty=False)

    def validate(self, attrs):
        if attrs["check_out"] <= attrs["check_in"]:
            raise serializers.ValidationError({"check_out": "Must be after check_in."})
        if (attrs["check_out"] - attrs["check_in"]).days > 90:
            raise serializers.ValidationError({"check_out": "A stay cannot exceed 90 nights."})
        has_legacy_room = attrs.get("physical_room_id") is not None
        has_rooms = bool(attrs.get("rooms"))
        if has_legacy_room == has_rooms:
            raise serializers.ValidationError({
                "rooms": "Send either rooms or the legacy physical_room_id fields, not both."
            })
        if has_rooms and any(
            field in self.initial_data
            for field in [
                "rate_plan_id", "meal_plan_link_id", "meal_plan_id", "meal_plan_ids", "breakfast_selected",
                "adults", "children", "extra_beds", "preferences",
            ]
        ):
            raise serializers.ValidationError({
                "rooms": "When rooms is provided, send room-specific fields inside each room."
            })
        if has_legacy_room and sum(bool(attrs.get(field)) for field in (
            "meal_plan_id", "meal_plan_link_id", "meal_plan_ids",
        )) > 1:
            raise serializers.ValidationError({
                "meal_plan_ids": "Send only one of meal_plan_ids, meal_plan_id, or meal_plan_link_id."
            })
        room_ids = [item["physical_room_id"] for item in attrs.get("rooms", [])]
        if len(room_ids) != len(set(room_ids)):
            raise serializers.ValidationError({"rooms": "The same physical room cannot be selected twice."})
        return attrs


class PaymentCreateSerializer(serializers.Serializer):
    class PaymentType:
        DEPOSIT = Payment.Type.DEPOSIT
        BALANCE = Payment.Type.BALANCE
        FULL_PAYMENT = Payment.Type.FULL_PAYMENT
        CHOICES = Payment.Type.choices

    payment_type = serializers.ChoiceField(choices=PaymentType.CHOICES, default=PaymentType.DEPOSIT)
    invoice_id = serializers.UUIDField(required=False)
    provider = serializers.CharField(max_length=50)
    provider_reference = serializers.CharField(max_length=255, required=False, allow_blank=True)
    status = serializers.ChoiceField(choices=[choice for choice in Payment.Status.choices if choice[0] != Payment.Status.REVERSED], default=Payment.Status.PAID)
    amount = serializers.DecimalField(max_digits=14, decimal_places=2, min_value=Decimal("0.01"), required=False)
    metadata = serializers.JSONField(required=False, default=dict)

    def validate(self, attrs):
        booking = self.context.get("booking")
        payment_type = attrs["payment_type"]
        invoice = None
        if booking and attrs.get("invoice_id"):
            invoice = booking.invoices.prefetch_related("receipts").filter(id=attrs["invoice_id"]).first()
            if not invoice:
                raise serializers.ValidationError({"invoice_id": "Invoice does not belong to this booking."})
        if booking and invoice is None:
            invoice = next(
                (item for item in booking.invoices.prefetch_related("receipts").order_by("issued_at", "id") if item.balance > 0 and item.status != Invoice.Status.VOID),
                None,
            )
        amount_due = invoice.balance if invoice else (max(booking.grand_total - booking.amount_paid, Decimal("0")) if booking else None)
        if amount_due is not None and amount_due <= 0:
            raise serializers.ValidationError({"amount": "This booking is already fully paid."})
        if payment_type == self.PaymentType.DEPOSIT:
            if "amount" not in attrs:
                raise serializers.ValidationError({"amount": "Amount is required for a deposit."})
        else:
            if "amount" not in attrs:
                attrs["amount"] = amount_due
            elif amount_due is not None and attrs["amount"] != amount_due:
                raise serializers.ValidationError({"amount": "Balance/full payment must equal the remaining amount due."})
        attrs["metadata"] = {**attrs.get("metadata", {}), "payment_type": payment_type}
        return attrs


class CorePaymentSuccessSerializer(serializers.Serializer):
    reconcile = serializers.BooleanField(required=False, default=False)
    booking_id = serializers.UUIDField(required=False)
    booking_public_token = serializers.UUIDField(required=False)
    business_id = serializers.IntegerField(min_value=1)
    payment = serializers.DictField()
    aya = serializers.DictField(required=False, default=dict)

    def validate(self, attrs):
        if not attrs.get("booking_id") and not attrs.get("booking_public_token"):
            raise serializers.ValidationError("booking_id or booking_public_token is required.")

        payment = attrs.get("payment") or {}
        try:
            attrs["amount"] = Decimal(str(payment["amount"]))
        except (KeyError, TypeError, ValueError):
            raise serializers.ValidationError({"payment.amount": "A valid payment amount is required."})
        if attrs["amount"] <= 0:
            raise serializers.ValidationError({"payment.amount": "Payment amount must be greater than zero."})

        attrs["currency"] = str(payment.get("currency") or "MMK")
        attrs["payment_reference"] = str(payment.get("payment_reference") or payment.get("provider_payment_id") or "")
        if not attrs["payment_reference"]:
            raise serializers.ValidationError({"payment.payment_reference": "Payment reference is required."})
        return attrs


class RefundCreateSerializer(serializers.Serializer):
    payment_id = serializers.UUIDField()
    amount = serializers.DecimalField(max_digits=14, decimal_places=2, min_value=Decimal("0.01"))
    provider_reference = serializers.CharField(max_length=255, required=False, allow_blank=True)


class RoomAssignmentCreateSerializer(serializers.Serializer):
    booking_room_id = serializers.IntegerField(min_value=1)
    physical_room_id = serializers.IntegerField(min_value=1)


class RoomUnassignmentSerializer(serializers.Serializer):
    assignment_id = serializers.IntegerField(min_value=1)


class RoomChangeSerializer(serializers.Serializer):
    assignment_id = serializers.IntegerField(min_value=1)
    physical_room_id = serializers.IntegerField(min_value=1)


class RoomAssignmentSerializer(serializers.ModelSerializer):
    room_number = serializers.CharField(source="physical_room.room_number", read_only=True)

    class Meta:
        model = RoomAssignment
        fields = "__all__"
