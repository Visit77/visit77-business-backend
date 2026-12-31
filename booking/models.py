import uuid
import secrets
import string
from zoneinfo import ZoneInfo
from datetime import time
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.db.models.functions import Lower
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from booking.storage import get_private_document_storage


def default_invoice_charges():
    return {
        "taxes": [{
            "title": "Tax",
            "mode": "included",
            "value": "0",
            "calculation_basis": "per_booking_per_night",
            "charge_kind": "tax",
        }],
        "service_charges": [{
            "title": "Service Charge",
            "mode": "percentage",
            "value": "0",
            "calculation_basis": "per_booking_per_night",
            "charge_kind": "service_charge",
        }],
    }


def default_ota_invoice_charges():
    return {"taxes": [], "service_charges": []}


class Hotel(models.Model):
    """Read-only projection of a Visit77 Core business."""

    class Package(models.TextChoices):
        FREE = "free", "Free Hotel"
        PMS = "pms", "PMS Only"
        OTA = "ota", "OTA Only"
        OTA_PMS = "ota_pms", "OTA + PMS"

    class InventoryMode(models.TextChoices):
        ROOM_TYPE_COUNT = "room_type_count", "Room type count"
        PHYSICAL_ROOM = "physical_room", "Physical room"

    class RemittancePayoutOption(models.TextChoices):
        WEEKLY = "weekly", "One time a week"
        TWICE_WEEKLY = "twice_weekly", "Two times a week"
        THREE_TIMES_WEEKLY = "three_times_weekly", "Three times a week"
        FIVE_TIMES_WEEKLY = "five_times_weekly", "Five times a week (Monday–Friday)"

    core_business_id = models.PositiveBigIntegerField(unique=True)
    document_code = models.CharField(max_length=4, unique=True, editable=False)
    name = models.CharField(max_length=255)
    slug = models.SlugField(max_length=255, blank=True)
    address = models.TextField(blank=True)
    phone = models.TextField(blank=True)
    cover_image_url = models.URLField(max_length=1000, blank=True)
    hourly_package_sequence = models.PositiveIntegerField(default=0, editable=False)
    base_currency = models.CharField(max_length=3, default="MMK")
    package = models.CharField(max_length=24, choices=Package.choices, default=Package.OTA)
    remittance_payout_option = models.CharField(
        max_length=24,
        choices=RemittancePayoutOption.choices,
        default=RemittancePayoutOption.FIVE_TIMES_WEEKLY,
        db_index=True,
    )
    previous_remittance_payout_option = models.CharField(
        max_length=24, choices=RemittancePayoutOption.choices, blank=True,
    )
    remittance_payout_effective_date = models.DateField(null=True, blank=True)

    def remittance_payout_option_for(self, day):
        if (
            self.remittance_payout_effective_date
            and day < self.remittance_payout_effective_date
            and self.previous_remittance_payout_option
        ):
            return self.previous_remittance_payout_option
        return self.remittance_payout_option

    inventory_mode = models.CharField(
        max_length=24,
        choices=InventoryMode.choices,
        default=InventoryMode.ROOM_TYPE_COUNT,
    )
    features = models.JSONField(default=dict, blank=True)
    ota_invoice_charges = models.JSONField(default=default_ota_invoice_charges, blank=True)
    pms_invoice_charges = models.JSONField(default=default_invoice_charges, blank=True)
    timezone = models.CharField(max_length=64, default="Asia/Yangon")
    check_in_time = models.TimeField(default=time(12, 0))
    check_out_time = models.TimeField(default=time(12, 0))
    is_active = models.BooleanField(default=True)
    core_snapshot = models.JSONField(default=dict, blank=True)
    access_snapshot = models.JSONField(default=dict, blank=True)
    core_updated_at = models.DateTimeField(null=True, blank=True)
    synced_at = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        if not self.document_code:
            for _ in range(100):
                candidate = "".join(secrets.choice(string.ascii_uppercase) for _ in range(4))
                if not Hotel.objects.filter(document_code=candidate).exists():
                    self.document_code = candidate
                    break
            else:
                raise RuntimeError("Unable to allocate a unique hotel document code.")
            if kwargs.get("update_fields") is not None:
                kwargs["update_fields"] = set(kwargs["update_fields"]) | {"document_code"}
        with transaction.atomic():
            created = self._state.adding
            if not created:
                current = Hotel.objects.select_for_update().only('hourly_package_sequence').get(pk=self.pk)
                self.hourly_package_sequence = max(self.hourly_package_sequence, current.hourly_package_sequence)
            result = super().save(*args, **kwargs)
            if created:
                from booking.hourly_packages import seed_default_packages
                seed_default_packages(self)
            return result

    def has_feature(self, key):
        return bool((self.features or {}).get(key))

    @property
    def direct_booking_trial_active(self):
        trial = (self.access_snapshot or {}).get("trial") or {}
        trial_ends_at = (
            parse_datetime(str(trial.get("ends_at") or "")) if trial else None
        )
        return bool(
            trial.get("is_active", False)
            and (trial_ends_at is None or trial_ends_at > timezone.now())
        )

    @property
    def public_booking_enabled(self):
        snapshot = self.access_snapshot or {}
        if self.direct_booking_trial_active:
            return False
        return snapshot.get("public_booking_enabled", True) is not False


class InvoiceChargeBase(models.Model):
    class ChargeType(models.TextChoices):
        TAX = "tax", "Tax"
        SERVICE = "service", "Service"

    class ChargeKind(models.TextChoices):
        TAX = "tax", "Tax"
        OTHER_TAX = "other_tax", "Other Tax"
        SERVICE_CHARGE = "service_charge", "Service Charge"
        OTHER_CHARGE = "other_charge", "Other Charge"

    class Mode(models.TextChoices):
        DO_NOT_SHOW = "do_not_show", "Do not show"
        INCLUDED = "included", "Included"
        PERCENTAGE = "percentage", "Percentage"
        FIXED = "fixed", "Fixed amount"

    class CalculationBasis(models.TextChoices):
        PER_BOOKING_PER_NIGHT = "per_booking_per_night", "Per booking / night"
        PER_GUEST_PER_NIGHT = "per_guest_per_night", "Per guest / night"
        PER_ROOM_PER_NIGHT = "per_room_per_night", "Per room / night"

    hotel = models.ForeignKey(Hotel, on_delete=models.CASCADE)
    charge_type = models.CharField(max_length=16, choices=ChargeType.choices)
    charge_kind = models.CharField(max_length=32, choices=ChargeKind.choices)
    title = models.CharField(max_length=100)
    mode = models.CharField(max_length=20, choices=Mode.choices)
    value = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    calculation_basis = models.CharField(
        max_length=32,
        choices=CalculationBasis.choices,
        default=CalculationBasis.PER_BOOKING_PER_NIGHT,
    )
    sort_order = models.PositiveSmallIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True


class OTAInvoiceCharge(InvoiceChargeBase):
    class Meta:
        ordering = ["charge_type", "sort_order", "id"]
        constraints = [
            models.UniqueConstraint(
                Lower("title"), "hotel",
                name="uniq_ota_invoice_charge_name_ci",
            ),
        ]


class PMSInvoiceCharge(InvoiceChargeBase):
    class Meta:
        ordering = ["charge_type", "sort_order", "id"]
        constraints = [
            models.UniqueConstraint(
                Lower("title"), "hotel",
                name="uniq_pms_invoice_charge_name_ci",
            ),
        ]


class RoomType(models.Model):
    """Core owns descriptive data; this service owns sellability and inventory."""

    class BreakfastPlanType(models.TextChoices):
        NO_BREAKFAST = "no_breakfast", "No Breakfast"
        INCLUDED_IN_ROOM_PRICE = "included_in_room_price", "Breakfast Included In Room Price"
        HOTEL_DEFAULT_PRICE = "hotel_default_price", "Use Hotel Default Breakfast Price"
        CUSTOM_PRICE = "custom_price", "Use Custom Breakfast Price"

    hotel = models.ForeignKey(Hotel, on_delete=models.CASCADE, related_name="room_types")
    core_room_type_id = models.PositiveBigIntegerField()
    name = models.CharField(max_length=255)
    description = models.TextField(blank=True)
    cover_image_url = models.URLField(max_length=1000, blank=True)
    max_adults = models.PositiveSmallIntegerField(default=1)
    max_children = models.PositiveSmallIntegerField(default=0)
    max_occupancy = models.PositiveSmallIntegerField(default=1)
    breakfast_plan_type = models.CharField(max_length=32, choices=BreakfastPlanType.choices, default=BreakfastPlanType.NO_BREAKFAST)
    breakfast_custom_local_base_price = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    breakfast_custom_local_usd_display_price = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    breakfast_custom_foreign_base_price = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    breakfast_custom_foreign_usd_display_price = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    default_inventory = models.PositiveSmallIntegerField(default=0)
    room_type_count_inventory = models.PositiveSmallIntegerField(default=0)
    room_type_count_configured = models.BooleanField(default=False)
    room_price_setup = models.BooleanField(default=False, db_index=True)
    extra_bed_local_mmk_price = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    extra_bed_local_usd_price = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    extra_bed_foreign_mmk_price = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    extra_bed_foreign_usd_price = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    local_mmk_price = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    local_usd_price = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    foreign_mmk_price = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    foreign_usd_price = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    booking_enabled = models.BooleanField(default=True)
    core_active = models.BooleanField(default=True)
    core_snapshot = models.JSONField(default=dict, blank=True)
    synced_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["hotel", "core_room_type_id"], name="uniq_core_room_type_per_hotel")]

    @property
    def extra_bed_price_set_up(self):
        return any(
            getattr(self, f"extra_bed_{market}_{currency}_price") is not None
            for market in ("local", "foreign")
            for currency in ("mmk", "usd")
        )

    def __str__(self):
        return f"{self.hotel.name} / {self.name}"


class MealPlan(models.Model):
    class PlanType(models.TextChoices):
        SINGLE = "single", "Single Meal"
        PACKAGE = "package", "Meal Package"

    class Availability(models.TextChoices):
        GUEST_ONLY = "guest_only", "Guest Only"
        PUBLIC = "public", "Public / Walk-in"

    hotel = models.ForeignKey(Hotel, on_delete=models.CASCADE, related_name="meal_plans")
    core_meal_plan_id = models.PositiveBigIntegerField()
    name = models.CharField(max_length=255)
    description = models.TextField(blank=True)
    plan_type = models.CharField(max_length=16, default="single")
    package_pricing_mode = models.CharField(max_length=32, default="sum_default_prices")
    components = models.JSONField(default=list, blank=True)
    included_meals = models.JSONField(default=list, blank=True)
    meal_windows = models.JSONField(default=dict, blank=True)
    availability = models.CharField(max_length=32, choices=Availability.choices, default=Availability.GUEST_ONLY)
    local_base_price = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    local_usd_display_price = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    foreign_base_price = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    foreign_usd_display_price = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    is_default_for_room_type_breakfast = models.BooleanField(default=False)
    core_active = models.BooleanField(default=True)
    core_snapshot = models.JSONField(default=dict, blank=True)
    synced_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["name", "id"]
        constraints = [
            models.UniqueConstraint(fields=["hotel", "core_meal_plan_id"], name="uniq_core_meal_plan_per_hotel"),
            models.UniqueConstraint(fields=["hotel"], condition=models.Q(is_default_for_room_type_breakfast=True), name="uniq_booking_default_breakfast_per_hotel"),
        ]

    def __str__(self):
        return f"{self.hotel.name} / {self.name}"

    @property
    def includes_breakfast(self):
        return "breakfast" in (self.included_meals or [])


class RoomTypeMealPlan(models.Model):
    class PricingMode(models.TextChoices):
        HOTEL_DEFAULT = "hotel_default", "Use Hotel Default Meal Price"
        CUSTOM = "custom", "Use Custom Room Type Meal Price"
        INCLUDED_IN_ROOM_PRICE = "included_in_room_price", "Included In Room Price"

    room_type = models.ForeignKey(RoomType, on_delete=models.CASCADE, related_name="meal_plan_links")
    meal_plan = models.ForeignKey(MealPlan, on_delete=models.PROTECT, related_name="room_type_links")
    is_included = models.BooleanField(default=False)
    is_default = models.BooleanField(default=False)
    is_guest_selectable = models.BooleanField(default=True)
    use_hotel_default_price = models.BooleanField(default=True)
    pricing_mode = models.CharField(max_length=32, choices=PricingMode.choices, default=PricingMode.HOTEL_DEFAULT)
    local_base_price = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    local_usd_display_price = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    foreign_base_price = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    foreign_usd_display_price = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    core_snapshot = models.JSONField(default=dict, blank=True)
    synced_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["id"]
        constraints = [
            models.UniqueConstraint(fields=["room_type", "meal_plan"], name="uniq_booking_room_type_meal_plan"),
        ]

    @property
    def is_price_included_in_room_price(self):
        return self.pricing_mode == self.PricingMode.INCLUDED_IN_ROOM_PRICE or self.is_included

    @property
    def effective_local_base_price(self):
        if self.is_price_included_in_room_price:
            return Decimal("0")
        return self.meal_plan.local_base_price if self.use_hotel_default_price else self.local_base_price

    @property
    def effective_local_usd_display_price(self):
        if self.is_price_included_in_room_price:
            return Decimal("0")
        return self.meal_plan.local_usd_display_price if self.use_hotel_default_price else self.local_usd_display_price

    @property
    def effective_foreign_base_price(self):
        if self.is_price_included_in_room_price:
            return Decimal("0")
        return self.meal_plan.foreign_base_price if self.use_hotel_default_price else self.foreign_base_price

    @property
    def effective_foreign_usd_display_price(self):
        if self.is_price_included_in_room_price:
            return Decimal("0")
        return self.meal_plan.foreign_usd_display_price if self.use_hotel_default_price else self.foreign_usd_display_price

class PhysicalRoom(models.Model):
    class Status(models.TextChoices):
        VACANT = "vacant", "Vacant"
        OCCUPIED = "occupied", "Occupied"
        CLEANING = "cleaning", "Cleaning"
        OUT_OF_SERVICE = "out_of_service", "Out of service"

    hotel = models.ForeignKey(Hotel, on_delete=models.CASCADE, related_name="physical_rooms")
    room_type = models.ForeignKey(RoomType, on_delete=models.PROTECT, related_name="physical_rooms")
    core_physical_room_id = models.PositiveBigIntegerField(null=True, blank=True)
    core_building_id = models.PositiveBigIntegerField(null=True, blank=True)
    core_floor_id = models.PositiveBigIntegerField(null=True, blank=True)
    room_number = models.CharField(max_length=50)
    floor = models.CharField(max_length=50, blank=True)
    building = models.CharField(max_length=120, blank=True)
    status = models.CharField(max_length=32, choices=Status.choices, default=Status.VACANT)
    note = models.TextField(blank=True)
    is_active = models.BooleanField(default=True)
    ota_enabled = models.BooleanField(default=True)
    ota_sale_open = models.BooleanField(default=True)
    core_snapshot = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["building", "floor", "room_number"]
        constraints = [
            models.UniqueConstraint(fields=["hotel", "room_number"], name="uniq_room_number_per_hotel"),
            models.UniqueConstraint(
                fields=["hotel", "core_physical_room_id"],
                condition=models.Q(core_physical_room_id__isnull=False),
                name="uniq_core_physical_room_per_hotel",
            ),
        ]
        indexes = [
            models.Index(fields=["hotel", "core_building_id"], name="booking_phy_hotel_i_2e5f4d_idx"),
            models.Index(fields=["hotel", "core_floor_id"], name="booking_phy_hotel_i_c2a08a_idx"),
        ]

    def clean(self):
        if self.room_type_id and self.hotel_id and self.room_type.hotel_id != self.hotel_id:
            raise ValidationError("Room type must belong to the same hotel.")


class PhysicalRoomBlock(models.Model):
    physical_room = models.ForeignKey(PhysicalRoom, on_delete=models.CASCADE, related_name="blocks")
    start_date = models.DateField()
    end_date = models.DateField()
    note = models.TextField(blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["start_date", "end_date", "id"]
        indexes = [
            models.Index(fields=["physical_room", "start_date", "end_date"], name="booking_room_block_dates_idx"),
        ]


    def save(self, *args, **kwargs):
        with transaction.atomic():
            room = PhysicalRoom.objects.select_for_update().get(pk=self.physical_room_id)
            if self.is_active:
                from datetime import datetime, time, timedelta
                from zoneinfo import ZoneInfo
                from booking.hourly_services import overlapping_hourly_room_ids
                from rest_framework.exceptions import ValidationError as APIValidationError
                tz = ZoneInfo(room.hotel.timezone)
                start = datetime.combine(self.start_date, time.min, tzinfo=tz)
                end = datetime.combine(self.end_date + timedelta(days=1), time.min, tzinfo=tz)
                if room.pk in overlapping_hourly_room_ids(room.hotel, start, end):
                    raise APIValidationError('This room has an hourly booking or cleaning buffer in the blocked period.')
            return super().save(*args, **kwargs)


class RatePlan(models.Model):
    class Source(models.TextChoices):
        CORE = "core", "Core generated"
        BOOKING = "booking", "Booking Engine"

    class GuestMarket(models.TextChoices):
        ALL = "all", "All"
        LOCAL = "local", "Local"
        FOREIGN = "foreign", "Foreign"

    room_type = models.ForeignKey(RoomType, on_delete=models.CASCADE, related_name="rate_plans")
    core_rate_plan_id = models.CharField(max_length=120, blank=True, default="")
    source = models.CharField(max_length=16, choices=Source.choices, default=Source.BOOKING)
    is_default = models.BooleanField(default=False)
    code = models.SlugField(max_length=80)
    name = models.CharField(max_length=255)
    guest_market = models.CharField(max_length=16, choices=GuestMarket.choices, default=GuestMarket.ALL)
    base_price = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    usd_display_price = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    extra_bed_base_price = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    extra_bed_usd_display_price = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    currency = models.CharField(max_length=3, default="MMK")
    default_price = models.DecimalField(max_digits=14, decimal_places=2)
    extra_bed_price = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    breakfast_included = models.BooleanField(default=False)
    refundable = models.BooleanField(default=True)
    cancellation_policy = models.JSONField(default=dict, blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["room_type", "code"], name="uniq_rate_plan_code"),
            models.UniqueConstraint(
                fields=["core_rate_plan_id"],
                condition=~models.Q(core_rate_plan_id=""),
                name="uniq_nonblank_core_rate_plan_id",
            ),
        ]

    def save(self, *args, **kwargs):
        if self.base_price == 0 and self.default_price:
            self.base_price = self.default_price
        if self.default_price != self.base_price:
            self.default_price = self.base_price
        if self.extra_bed_base_price == 0 and self.extra_bed_price:
            self.extra_bed_base_price = self.extra_bed_price
        if self.extra_bed_price != self.extra_bed_base_price:
            self.extra_bed_price = self.extra_bed_base_price
        update_fields = kwargs.get("update_fields")
        if update_fields is not None:
            update_fields = set(update_fields)
            if "default_price" in update_fields or "base_price" in update_fields:
                update_fields.update({"default_price", "base_price"})
            if "extra_bed_price" in update_fields or "extra_bed_base_price" in update_fields:
                update_fields.update({"extra_bed_price", "extra_bed_base_price"})
            kwargs["update_fields"] = update_fields
        super().save(*args, **kwargs)


class RoomPriceDiscount(models.Model):
    class TimingMode(models.TextChoices):
        MANUAL = "manual", "Start now, end manually"
        SCHEDULED = "scheduled", "Scheduled"

    room_type = models.ForeignKey(RoomType, on_delete=models.CASCADE, related_name="price_discounts")
    timing_mode = models.CharField(max_length=16, choices=TimingMode.choices)
    start_date = models.DateField()
    end_date = models.DateField(null=True, blank=True)
    local_mmk_price = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    local_usd_price = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    foreign_mmk_price = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    foreign_usd_price = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    local_mmk_percentage = models.DecimalField(max_digits=7, decimal_places=2, null=True, blank=True)
    local_usd_percentage = models.DecimalField(max_digits=7, decimal_places=2, null=True, blank=True)
    foreign_mmk_percentage = models.DecimalField(max_digits=7, decimal_places=2, null=True, blank=True)
    foreign_usd_percentage = models.DecimalField(max_digits=7, decimal_places=2, null=True, blank=True)
    ended_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-start_date", "-id"]
        indexes = [models.Index(fields=["room_type", "start_date", "end_date", "ended_at"], name="room_price_discount_dates_idx")]


class DailyInventory(models.Model):
    room_type = models.ForeignKey(RoomType, on_delete=models.CASCADE, related_name="daily_inventory")
    stay_date = models.DateField()
    total_rooms = models.PositiveSmallIntegerField()
    held_rooms = models.PositiveSmallIntegerField(default=0)
    reserved_rooms = models.PositiveSmallIntegerField(default=0)
    closed_rooms = models.PositiveSmallIntegerField(default=0)
    stop_sell = models.BooleanField(default=False)

    class Meta:
        ordering = ["stay_date"]
        constraints = [models.UniqueConstraint(fields=["room_type", "stay_date"], name="uniq_inventory_day")]
        indexes = [models.Index(fields=["room_type", "stay_date"])]

    @property
    def available_rooms(self):
        if self.stop_sell:
            return 0
        return max(
            self.total_rooms - self.held_rooms - self.reserved_rooms - self.closed_rooms,
            0,
        )


class OTAInventoryClosure(models.Model):
    class ClosureMode(models.TextChoices):
        SCHEDULED = "scheduled", "Scheduled"
        CLOSE_NOW = "close_now", "Close now"

    room_type = models.ForeignKey(
        RoomType,
        on_delete=models.CASCADE,
        related_name="ota_inventory_closures",
    )
    closure_mode = models.CharField(
        max_length=16, choices=ClosureMode.choices, default=ClosureMode.SCHEDULED,
    )
    start_date = models.DateField()
    end_date = models.DateField(null=True, blank=True)
    close_all = models.BooleanField(default=False)
    rooms_to_close = models.PositiveSmallIntegerField(default=0)
    note = models.CharField(max_length=500, blank=True)
    created_by_core_user_id = models.PositiveBigIntegerField(null=True, blank=True)
    reopened_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["start_date", "end_date", "id"]
        indexes = [
            models.Index(
                fields=["room_type", "start_date", "end_date"],
                name="booking_ota_close_dates_idx",
            ),
        ]


class DailyRate(models.Model):
    rate_plan = models.ForeignKey(RatePlan, on_delete=models.CASCADE, related_name="daily_rates")
    stay_date = models.DateField()
    base_price = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    usd_display_price = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    price = models.DecimalField(max_digits=14, decimal_places=2)
    min_stay = models.PositiveSmallIntegerField(default=1)
    closed_to_arrival = models.BooleanField(default=False)
    closed_to_departure = models.BooleanField(default=False)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["rate_plan", "stay_date"], name="uniq_daily_rate")]

    def save(self, *args, **kwargs):
        if self.base_price == 0 and self.price:
            self.base_price = self.price
        if self.price != self.base_price:
            self.price = self.base_price
        update_fields = kwargs.get("update_fields")
        if update_fields is not None and ("price" in update_fields or "base_price" in update_fields):
            kwargs["update_fields"] = set(update_fields).union({"price", "base_price"})
        super().save(*args, **kwargs)


class RatePeriod(models.Model):
    """Effective-dated rate schedule; DailyRate remains the highest-priority override."""

    rate_plan = models.ForeignKey(RatePlan, on_delete=models.CASCADE, related_name="rate_periods")
    name = models.CharField(max_length=120)
    start_date = models.DateField()
    end_date = models.DateField(null=True, blank=True, help_text="Null means no end date.")
    base_price = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    usd_display_price = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    price = models.DecimalField(max_digits=14, decimal_places=2)
    min_stay = models.PositiveSmallIntegerField(default=1)
    closed_to_arrival = models.BooleanField(default=False)
    closed_to_departure = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["start_date", "id"]
        indexes = [models.Index(fields=["rate_plan", "start_date", "end_date"])]

    def clean(self):
        from django.core.exceptions import ValidationError

        if self.end_date and self.end_date < self.start_date:
            raise ValidationError({"end_date": "Must be on or after start_date."})


    def save(self, *args, **kwargs):
        if self.base_price == 0 and self.price:
            self.base_price = self.price
        if self.price != self.base_price:
            self.price = self.base_price
        update_fields = kwargs.get("update_fields")
        if update_fields is not None and ("price" in update_fields or "base_price" in update_fields):
            kwargs["update_fields"] = set(update_fields).union({"price", "base_price"})
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.rate_plan_id}: {self.name} ({self.start_date} - {self.end_date or 'open'})"


class PhysicalRoomActionHistory(models.Model):
    class Action(models.TextChoices):
        RESERVED = "reserved", "Reserved"
        ROOM_ASSIGNED = "room_assigned", "Room assigned"
        ROOM_UNASSIGNED = "room_unassigned", "Room unassigned"
        ROOM_CHANGED = "room_changed", "Room changed"
        CHECKED_IN = "checked_in", "Checked in"
        CHECKED_OUT = "checked_out", "Checked out"
        CLEANING_STARTED = "cleaning_started", "Cleaning started"
        CLEANING_COMPLETED = "cleaning_completed", "Cleaning completed"
        VACANT = "vacant", "Vacant"
        STATUS_CHANGED = "status_changed", "Status changed"
        OUT_OF_SERVICE_STARTED = "out_of_service_started", "Out of service started"
        OUT_OF_SERVICE_ENDED = "out_of_service_ended", "Out of service ended"
        BLOCK_CREATED = "block_created", "Block created"
        BLOCK_UPDATED = "block_updated", "Block updated"
        UNBLOCKED = "unblocked", "Unblocked"
        OTA_SALE_OPENED = "ota_sale_opened", "OTA sale opened"
        OTA_SALE_CLOSED = "ota_sale_closed", "OTA sale closed"

    class ActorType(models.TextChoices):
        HOTEL_ADMIN = "hotel_admin", "Hotel admin"
        GUEST = "guest", "Guest"
        OTA = "ota", "OTA"
        SYSTEM = "system", "System"

    physical_room = models.ForeignKey(
        PhysicalRoom, on_delete=models.CASCADE, related_name="action_history",
    )
    booking = models.ForeignKey(
        "Booking", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="physical_room_history",
    )
    block = models.ForeignKey(
        PhysicalRoomBlock, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="action_history",
    )
    action = models.CharField(max_length=40, choices=Action.choices)
    actor_type = models.CharField(
        max_length=24, choices=ActorType.choices, default=ActorType.SYSTEM,
    )
    actor_core_user_id = models.PositiveBigIntegerField(null=True, blank=True)
    old_status = models.CharField(max_length=32, blank=True)
    new_status = models.CharField(max_length=32, blank=True)
    note = models.TextField(blank=True)
    metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(fields=["physical_room", "created_at"], name="booking_room_hist_date_idx"),
            models.Index(fields=["physical_room", "action"], name="booking_room_hist_action_idx"),
        ]


class AddOnTemplate(models.Model):
    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        PUBLISHED = "published", "Published"
        ARCHIVED = "archived", "Archived"

    code = models.SlugField(max_length=80)
    version = models.PositiveIntegerField(default=1)
    name = models.CharField(max_length=255)
    description = models.TextField(blank=True)
    allowed_pricing_units = models.JSONField(default=list)
    configuration_schema = models.JSONField(default=dict)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.DRAFT)
    created_by_core_user_id = models.PositiveBigIntegerField(null=True, blank=True)
    published_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["code", "version"], name="uniq_add_on_template_version"),
            models.UniqueConstraint(
                fields=["code"],
                condition=models.Q(status="published"),
                name="uniq_published_add_on_template_code",
            ),
        ]
        ordering = ["name", "-version", "id"]


class AddOnTemplateRequest(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        REVIEWING = "reviewing", "Reviewing"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"

    hotel = models.ForeignKey(Hotel, on_delete=models.CASCADE, related_name="add_on_template_requests")
    requested_name = models.CharField(max_length=255)
    description = models.TextField(blank=True)
    suggested_pricing_units = models.JSONField(default=list, blank=True)
    suggested_schema = models.JSONField(default=dict, blank=True)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING)
    requested_by_core_user_id = models.PositiveBigIntegerField(null=True, blank=True)
    reviewed_by_core_user_id = models.PositiveBigIntegerField(null=True, blank=True)
    admin_note = models.TextField(blank=True)
    approved_template = models.ForeignKey(
        AddOnTemplate,
        on_delete=models.SET_NULL,
        related_name="approved_requests",
        null=True,
        blank=True,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    reviewed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at", "-id"]


class AddOn(models.Model):
    class PricingUnit(models.TextChoices):
        PER_BOOKING = "per_booking", "Per booking"
        PER_NIGHT = "per_night", "Per night"
        PER_UNIT = "per_unit", "Per unit"

    hotel = models.ForeignKey(Hotel, on_delete=models.CASCADE, related_name="add_ons")
    template = models.ForeignKey(AddOnTemplate, on_delete=models.PROTECT, related_name="add_ons", null=True, blank=True)
    service_type = models.CharField(max_length=80, default="custom")
    code = models.SlugField(max_length=80)
    name = models.CharField(max_length=255)
    description = models.TextField(blank=True)
    pricing_unit = models.CharField(max_length=20, choices=PricingUnit.choices, default=PricingUnit.PER_BOOKING)
    price = models.DecimalField(max_digits=14, decimal_places=2)
    currency = models.CharField(max_length=3, default="MMK")
    configuration_schema = models.JSONField(default=dict, blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["hotel", "code"], name="uniq_add_on_code")]


# Kept for existing historical codes and compatibility with old imports.
BOOKING_CODE_PREFIX = "V77H-"
BOOKING_CODES_PER_SERIES = 9_999_999
DOCUMENT_CODES_PER_SERIES = 9_999_999


def format_booking_code(sequence_value):
    """Format a one-based sequence, rolling to the next letter every 10 million."""
    if sequence_value < 1:
        raise ValueError("Booking code sequence must be positive.")
    series_index, number = divmod(sequence_value - 1, BOOKING_CODES_PER_SERIES)
    if series_index >= 26:
        raise ValueError("Booking code series A-Z has been exhausted.")
    series = chr(ord("A") + series_index)
    return f"{BOOKING_CODE_PREFIX}{series}{number + 1:08d}"


def _format_document_code(sequence_value, prefix):
    """Format a one-based invoice/receipt sequence using A-Z series."""
    if sequence_value < 1:
        raise ValueError("Document code sequence must be positive.")
    series_index, number = divmod(sequence_value - 1, DOCUMENT_CODES_PER_SERIES)
    if series_index >= 26:
        raise ValueError("Document code series A-Z has been exhausted.")
    series = chr(ord("A") + series_index)
    return f"{prefix}{series}{number + 1:07d}"


def format_invoice_number(sequence_value):
    return _format_document_code(sequence_value, "V77-INV-")


def format_receipt_number(sequence_value):
    return _format_document_code(sequence_value, "V77-REC-")


class BookingCodeSequence(models.Model):
    """Legacy counter retained for previously issued booking codes."""

    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    last_value = models.PositiveBigIntegerField(default=0)


class InvoiceNumberSequence(models.Model):
    """Legacy counter retained for previously issued invoice numbers."""

    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    last_value = models.PositiveBigIntegerField(default=0)


class ReceiptNumberSequence(models.Model):
    """Legacy counter retained for previously issued receipt numbers."""

    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    last_value = models.PositiveBigIntegerField(default=0)


class HotelDocumentSequence(models.Model):
    hotel = models.ForeignKey(Hotel, on_delete=models.PROTECT)
    year = models.PositiveSmallIntegerField()
    kind = models.CharField(
        max_length=3,
        choices=[("INV", "Invoice"), ("REC", "Receipt"), ("RES", "Reservation")],
    )
    last_value = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["hotel", "year", "kind"], name="uniq_hotel_document_year_kind")]


class HourlyBookingYearSequence(models.Model):
    year = models.PositiveSmallIntegerField(primary_key=True)
    last_value = models.PositiveIntegerField(default=0)


class OTABookingYearSequence(models.Model):
    year = models.PositiveSmallIntegerField(primary_key=True)
    last_value = models.PositiveIntegerField(default=0)


class OTADocumentYearSequence(models.Model):
    year = models.PositiveSmallIntegerField()
    kind = models.CharField(
        max_length=3,
        choices=[("INV", "Invoice"), ("REC", "Receipt")],
    )
    last_value = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["year", "kind"],
                name="uniq_ota_document_year_kind",
            ),
        ]


def _hotel_year(hotel):
    return timezone.localtime(timezone.now(), ZoneInfo(hotel.timezone)).year


def _random_booking_code():
    alphabet = string.ascii_uppercase + string.digits
    for _ in range(100):
        candidate = "".join(secrets.choice(alphabet) for _ in range(6))
        if not Booking.objects.filter(booking_code=candidate).exists():
            return candidate
    raise RuntimeError("Unable to allocate a unique booking code.")


def _next_document_number(hotel, kind):
    year = _hotel_year(hotel)
    sequence, _ = HotelDocumentSequence.objects.select_for_update().get_or_create(
        hotel=hotel, year=year, kind=kind,
    )
    sequence.last_value += 1
    if sequence.last_value > 999999:
        raise ValueError("Hotel document sequence exhausted for this year.")
    sequence.save(update_fields=["last_value"])
    # The related Hotel instance may have been cached before an admin changed
    # its document code. Always format new documents with the current DB value.
    document_code = Hotel.objects.only("document_code").get(pk=hotel.pk).document_code
    return f"{document_code}-{kind}-{year % 100:02d}-{sequence.last_value:06d}"


def _next_ota_document_number(hotel, kind):
    year = _hotel_year(hotel)
    sequence, _ = OTADocumentYearSequence.objects.select_for_update().get_or_create(
        year=year,
        kind=kind,
    )
    sequence.last_value += 1
    if sequence.last_value > 999999:
        raise ValueError("OTA document sequence exhausted for this year.")
    sequence.save(update_fields=["last_value"])
    return f"V77-{kind}-{year % 100:02d}-{sequence.last_value:06d}"


class Booking(models.Model):
    class Source(models.TextChoices):
        OTA = "ota", "OTA"
        PMS = "pms", "PMS"
        HOURLY = "hourly", "Hourly"

    class Status(models.TextChoices):
        PENDING_PAYMENT = "pending_payment", "Pending payment"
        WAITING_PAYMENT = "waiting_payment", "Waiting payment"
        CONFIRMED = "confirmed", "Confirmed"
        CHECKED_IN = "checked_in", "Checked in"
        CHECKED_OUT = "checked_out", "Checked out"
        CANCELED = "canceled", "Canceled"
        EXPIRED = "expired", "Expired"

    PAYMENT_PENDING_STATUSES = (Status.PENDING_PAYMENT, Status.WAITING_PAYMENT)

    class SettlementStatus(models.TextChoices):
        UNPAID = "unpaid", "Unpaid"
        HELD = "held", "Held"
        AVAILABLE = "available", "Available"
        PENDING_REMITTANCE = "pending_remittance", "Pending remittance"
        CHECKED = "checked", "Checked"
        PAID = "paid", "Paid"
        RECEIVED = "received", "Received"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    reference = models.CharField(max_length=24, unique=True)
    booking_code = models.CharField(max_length=20, unique=True, editable=False)
    reservation_code = models.CharField(
        max_length=24,
        unique=True,
        null=True,
        blank=True,
        editable=False,
    )
    public_token = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    hotel = models.ForeignKey(Hotel, on_delete=models.PROTECT, related_name="bookings")
    booked_by_core_user_id = models.PositiveBigIntegerField(null=True, blank=True, db_index=True)
    hidden_from_my_bookings = models.BooleanField(default=False)
    core_customer_user_id = models.PositiveBigIntegerField(null=True, blank=True)
    idempotency_key = models.CharField(max_length=128, null=True, blank=True)
    status = models.CharField(max_length=32, choices=Status.choices, default=Status.PENDING_PAYMENT)
    source = models.CharField(max_length=24, choices=Source.choices, default=Source.OTA)
    is_no_show = models.BooleanField(default=False, db_index=True)
    hotel_ota_status = models.CharField(max_length=16, blank=True, default="", choices=[
        ("no_show", "No Show"), ("cancel", "Cancel"), ("refund", "Refund"),
    ])
    hotel_ota_note = models.TextField(blank=True, default="")
    hotel_ota_inventory_released = models.BooleanField(default=False)
    hotel_ota_status_updated_at = models.DateTimeField(null=True, blank=True)

    @property
    def hotel_ota_status_payload(self):
        return {
            "hotel_ota_status": self.hotel_ota_status or None,
            "hotel_ota_status_label": self.get_hotel_ota_status_display() if self.hotel_ota_status else None,
            "hotel_ota_note": self.hotel_ota_note,
            "hotel_ota_inventory_released": self.hotel_ota_inventory_released,
            "hotel_ota_status_updated_at": self.hotel_ota_status_updated_at,
        }

    @property
    def hotel_ota_remittance_note(self):
        label = self.get_hotel_ota_status_display() if self.hotel_ota_status else ""
        return label

    inventory_mode = models.CharField(
        max_length=24,
        choices=Hotel.InventoryMode.choices,
        default=Hotel.InventoryMode.PHYSICAL_ROOM,
    )
    source_name = models.CharField(max_length=120, blank=True)
    check_in = models.DateField()
    check_out = models.DateField()
    contact_name = models.CharField(max_length=255)
    contact_phone = models.CharField(max_length=64)
    contact_email = models.EmailField(blank=True)
    guest_market = models.CharField(max_length=16, choices=RatePlan.GuestMarket.choices, default=RatePlan.GuestMarket.LOCAL)
    currency = models.CharField(max_length=3, default="MMK")
    room_total = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    add_on_total = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    service_charge_total = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    tax_total = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    coupon_discount_snapshot = models.JSONField(default=list, blank=True)
    coupon_discount_amount = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    discount_total = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    grand_total = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    amount_paid = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    settlement_status = models.CharField(
        max_length=24,
        choices=SettlementStatus.choices,
        default=SettlementStatus.UNPAID,
        db_index=True,
    )
    settled_at = models.DateTimeField(null=True, blank=True)
    cancellation_policy_snapshot = models.JSONField(default=dict, blank=True)
    invoice_charge_snapshot = models.JSONField(default=dict, blank=True)
    special_request = models.TextField(blank=True)
    hold_expires_at = models.DateTimeField(null=True, blank=True)
    checked_in_at = models.DateTimeField(null=True, blank=True)
    checked_in_by_core_user_id = models.PositiveBigIntegerField(null=True, blank=True)
    check_in_verification_note = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [models.UniqueConstraint(fields=["hotel", "idempotency_key"], condition=models.Q(idempotency_key__isnull=False), name="uniq_booking_idempotency")]
        indexes = [models.Index(fields=["hotel", "check_in", "check_out"]), models.Index(fields=["reference"])]

    @property
    def coupon_discounts(self):
        return [{"name": item["name"], "amount": item["amount"]} for item in self.coupon_discount_snapshot]

    @property
    def price_before_coupon(self):
        return self.grand_total + self.coupon_discount_amount

    @property
    def nights(self):
        return (self.check_out - self.check_in).days

    def save(self, *args, **kwargs):
        with transaction.atomic():
            if self.source == self.Source.PMS and not self.reservation_code:
                self.reservation_code = _next_document_number(self.hotel, "RES")
            if not self.booking_code:
                if self.source == self.Source.HOURLY:
                    year = _hotel_year(self.hotel)
                    sequence, _ = HourlyBookingYearSequence.objects.select_for_update().get_or_create(year=year)
                    sequence.last_value += 1
                    if sequence.last_value > 999999:
                        raise ValueError("Hourly booking sequence exhausted for this year.")
                    sequence.save(update_fields=["last_value"])
                    self.booking_code = f"V77-HRS-{year % 100:02d}-{sequence.last_value:06d}"
                else:
                    self.booking_code = _random_booking_code()
            elif (
                self.source == self.Source.OTA
                and self.status == self.Status.CONFIRMED
                and self.amount_paid > 0
                and len(self.booking_code) == 6
            ):
                year = _hotel_year(self.hotel)
                sequence, _ = OTABookingYearSequence.objects.select_for_update().get_or_create(year=year)
                sequence.last_value += 1
                if sequence.last_value > 999999:
                    raise ValueError("OTA booking sequence exhausted for this year.")
                sequence.save(update_fields=["last_value"])
                self.booking_code = f"V77-HTL-{year % 100:02d}-{sequence.last_value:06d}"
            if kwargs.get("update_fields") is not None:
                kwargs["update_fields"] = set(kwargs["update_fields"]) | {
                    "booking_code", "reservation_code",
                }
            return super().save(*args, **kwargs)


class BookingRoom(models.Model):
    booking = models.ForeignKey(Booking, on_delete=models.CASCADE, related_name="rooms")
    room_type = models.ForeignKey(RoomType, on_delete=models.PROTECT, related_name="booking_rooms")
    rate_plan = models.ForeignKey(RatePlan, on_delete=models.PROTECT, related_name="booking_rooms")
    meal_plan_link = models.ForeignKey(RoomTypeMealPlan, on_delete=models.SET_NULL, related_name="booking_rooms", null=True, blank=True)
    quantity = models.PositiveSmallIntegerField(default=1)
    adults = models.PositiveSmallIntegerField(default=1)
    children = models.PositiveSmallIntegerField(default=0)
    extra_beds = models.PositiveSmallIntegerField(default=0)
    room_type_snapshot = models.JSONField(default=dict)
    rate_plan_snapshot = models.JSONField(default=dict)
    meal_plan_snapshot = models.JSONField(default=dict, blank=True)
    meal_plan_snapshots = models.JSONField(default=list, blank=True)
    breakfast_snapshot = models.JSONField(default=dict, blank=True)
    preference_snapshot = models.JSONField(default=dict, blank=True)
    option_total = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    meal_plan_total = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    breakfast_total = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    total = models.DecimalField(max_digits=14, decimal_places=2, default=0)


class RoomUpcomingRate(models.Model):
    room_type = models.ForeignKey(RoomType, on_delete=models.CASCADE, related_name="upcoming_rates")
    start_date = models.DateField()
    local_base_price = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    local_usd_price = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    foreign_base_price = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    foreign_usd_price = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    applied_at = models.DateTimeField(null=True, blank=True)
    previous_prices = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["start_date", "id"]
        constraints = [models.UniqueConstraint(fields=["room_type"], condition=models.Q(applied_at__isnull=True), name="one_pending_upcoming_room_rate")]


class RoomSeasonalRate(models.Model):
    room_type = models.ForeignKey(RoomType, on_delete=models.CASCADE, related_name="seasonal_rates")
    name = models.CharField(max_length=120, blank=True, default="")
    start_date = models.DateField()
    end_date = models.DateField()
    local_base_price = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    local_usd_price = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    foreign_base_price = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    foreign_usd_price = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    ended_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["start_date", "id"]
        constraints = [models.CheckConstraint(condition=models.Q(end_date__gte=models.F("start_date")), name="seasonal_dates_valid")]


class BookingRoomNight(models.Model):
    rate_snapshot = models.JSONField(default=dict, blank=True)
    booking_room = models.ForeignKey(BookingRoom, on_delete=models.CASCADE, related_name="nights")
    stay_date = models.DateField()
    unit_price = models.DecimalField(max_digits=14, decimal_places=2)
    quantity = models.PositiveSmallIntegerField(default=1)
    extra_bed_total = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    option_total = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    meal_plan_total = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    breakfast_total = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    total = models.DecimalField(max_digits=14, decimal_places=2)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["booking_room", "stay_date"], name="uniq_booking_room_night")]


class GuestProfile(models.Model):
    """Hotel-scoped identity used to connect immutable booking guest snapshots."""

    hotel = models.ForeignKey(Hotel, on_delete=models.CASCADE, related_name="guest_profiles")
    core_user_id = models.PositiveBigIntegerField(null=True, blank=True, db_index=True)
    name = models.CharField(max_length=255)
    phone = models.CharField(max_length=64, blank=True)
    normalized_phone = models.CharField(max_length=64, blank=True, db_index=True)
    email = models.EmailField(blank=True)
    normalized_email = models.EmailField(blank=True, db_index=True)
    possible_duplicate = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name", "id"]
        indexes = [
            models.Index(fields=["hotel", "normalized_phone"]),
            models.Index(fields=["hotel", "normalized_email"]),
        ]


class Guest(models.Model):
    booking = models.ForeignKey(Booking, on_delete=models.CASCADE, related_name="guests")
    profile = models.ForeignKey(
        GuestProfile,
        on_delete=models.SET_NULL,
        related_name="stay_guests",
        null=True,
        blank=True,
    )
    name = models.CharField(max_length=255)
    phone = models.CharField(max_length=64, blank=True)
    email = models.EmailField(blank=True)
    nationality = models.CharField(max_length=100, blank=True)
    nrc_number = models.CharField(max_length=100, blank=True)
    passport_number = models.CharField(max_length=100, blank=True)
    identity_type = models.CharField(max_length=50, blank=True)
    identity_number = models.CharField(max_length=100, blank=True)
    is_primary = models.BooleanField(default=False)


class GuestIdentityDocument(models.Model):
    class DocumentType(models.TextChoices):
        IDENTITY_PHOTO = "identity_photo", "Identity Photo"

    guest = models.ForeignKey(Guest, on_delete=models.CASCADE, related_name="identity_documents")
    document_type = models.CharField(max_length=24, choices=DocumentType.choices)
    document_number = models.CharField(max_length=100, blank=True)
    file = models.FileField(
        upload_to="booking/guest-identities/%Y/%m/",
        storage=get_private_document_storage,
    )
    is_verified = models.BooleanField(default=False)
    verified_at = models.DateTimeField(null=True, blank=True)
    verified_by_core_user_id = models.PositiveBigIntegerField(null=True, blank=True)
    uploaded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["document_type", "id"]
        constraints = [
            models.UniqueConstraint(fields=["guest", "document_type"], name="uniq_guest_identity_document_type"),
        ]


class BookingAddOn(models.Model):
    booking = models.ForeignKey(Booking, on_delete=models.CASCADE, related_name="add_ons")
    add_on = models.ForeignKey(AddOn, on_delete=models.PROTECT, related_name="booking_add_ons")
    quantity = models.PositiveSmallIntegerField(default=1)
    unit_price = models.DecimalField(max_digits=14, decimal_places=2)
    total = models.DecimalField(max_digits=14, decimal_places=2)
    configuration = models.JSONField(default=dict, blank=True)
    add_on_snapshot = models.JSONField(default=dict)


class RoomAssignment(models.Model):
    booking_room = models.ForeignKey(BookingRoom, on_delete=models.CASCADE, related_name="assignments")
    physical_room = models.ForeignKey(PhysicalRoom, on_delete=models.PROTECT, related_name="assignments")
    assigned_at = models.DateTimeField(auto_now_add=True)
    released_at = models.DateTimeField(null=True, blank=True)

    def save(self, *args, **kwargs):
        # Every OTA/PMS assignment, including manual moves, shares this room lock.
        with transaction.atomic():
            room = PhysicalRoom.objects.select_for_update().get(pk=self.physical_room_id)
            if self.released_at is None:
                from booking.hourly_services import assert_overnight_room_free
                assert_overnight_room_free(room, self.booking_room.booking)
            return super().save(*args, **kwargs)


class Invoice(models.Model):
    class ChargeScope(models.TextChoices):
        OTA = "ota", "OTA"
        PMS = "pms", "PMS"

    class Type(models.TextChoices):
        ROOM_BOOKING = "room_booking", "Room booking"
        STAY_EXTENSION = "stay_extension", "Stay extension"
        EXTRA_SERVICE = "extra_service", "Extra service"
        DAMAGE = "damage", "Damage charge"
        OTHER = "other", "Other"

    class Status(models.TextChoices):
        OPEN = "open", "Open"
        PARTIALLY_PAID = "partially_paid", "Partially paid"
        PAID = "paid", "Paid"
        VOID = "void", "Void"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    booking = models.ForeignKey(Booking, on_delete=models.PROTECT, related_name="invoices")
    invoice_number = models.CharField(max_length=32, unique=True, blank=True, editable=False)
    invoice_type = models.CharField(max_length=24, choices=Type.choices, default=Type.OTHER)
    charge_scope = models.CharField(max_length=8, choices=ChargeScope.choices, default=ChargeScope.PMS)
    charge_snapshot = models.JSONField(default=dict, blank=True)
    status = models.CharField(max_length=24, choices=Status.choices, default=Status.OPEN)
    currency = models.CharField(max_length=3)
    subtotal = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    tax_total = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    coupon_discount_amount = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    discount_total = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    total = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    note = models.TextField(blank=True)
    issued_at = models.DateTimeField(auto_now_add=True)
    voided_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["issued_at", "id"]

    def save(self, *args, **kwargs):
        if self.invoice_number:
            return super().save(*args, **kwargs)

        with transaction.atomic():
            self.invoice_number = (
                _next_ota_document_number(self.booking.hotel, "INV")
                if self.booking.source == Booking.Source.OTA
                else _next_document_number(self.booking.hotel, "INV")
            )
            if kwargs.get("update_fields") is not None:
                kwargs["update_fields"] = set(kwargs["update_fields"]) | {"invoice_number"}
            return super().save(*args, **kwargs)

    @property
    def paid_amount(self):
        return sum(
            (
                payment.amount - payment.refunded_amount
                for payment in self.receipts.all()
                if payment.status in [Payment.Status.PAID, Payment.Status.PARTIALLY_REFUNDED]
            ),
            Decimal("0"),
        )

    @property
    def balance(self):
        return max(self.total - self.paid_amount, Decimal("0"))


class InvoiceLine(models.Model):
    invoice = models.ForeignKey(Invoice, on_delete=models.CASCADE, related_name="lines")
    description = models.CharField(max_length=255)
    quantity = models.DecimalField(max_digits=10, decimal_places=2, default=1)
    unit_price = models.DecimalField(max_digits=14, decimal_places=2)
    total = models.DecimalField(max_digits=14, decimal_places=2)
    metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["id"]


class Payment(models.Model):
    class Type(models.TextChoices):
        DEPOSIT = "deposit", "Deposit"
        FULL_PAYMENT = "full_payment", "Full payment"
        BALANCE = "balance", "Remaining balance"

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        PAID = "paid", "Paid"
        FAILED = "failed", "Failed"
        REVERSED = "reversed", "Reversed"
        REFUNDED = "refunded", "Refunded"
        PARTIALLY_REFUNDED = "partially_refunded", "Partially refunded"

    class Provider(models.TextChoices):
        COUPON = "coupon", "Visit77 coupon"
        DEMO = "demo", "Demo"
        AYA = "aya", "AYA"
        CASH = "cash", "Cash"
        MMQR = "mmqr", "MMQR"
        OTHER = "other", "Other"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    booking = models.ForeignKey(Booking, on_delete=models.PROTECT, related_name="payments")
    invoice = models.ForeignKey(
        Invoice, on_delete=models.PROTECT, related_name="receipts", null=True, blank=True,
    )
    payment_type = models.CharField(max_length=24, choices=Type.choices, default=Type.FULL_PAYMENT)
    provider = models.CharField(max_length=50, choices=Provider.choices)
    provider_reference = models.CharField(max_length=255, blank=True)
    status = models.CharField(max_length=32, choices=Status.choices, default=Status.PENDING)
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    refunded_amount = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    currency = models.CharField(max_length=3)
    invoice_number = models.CharField(max_length=32)
    receipt_number = models.CharField(max_length=32, unique=True, null=True, blank=True)
    receipt_snapshot = models.JSONField(default=dict, blank=True)
    receipt_pdf = models.FileField(
        upload_to="booking/receipts/%Y/%m/",
        storage=get_private_document_storage,
        null=True,
        blank=True,
        editable=False,
    )
    receipt_pdf_generated_at = models.DateTimeField(null=True, blank=True, editable=False)
    metadata = models.JSONField(default=dict, blank=True)
    paid_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def save(self, *args, **kwargs):
        receipt_statuses = {
            self.Status.PAID,
            self.Status.REFUNDED,
            self.Status.PARTIALLY_REFUNDED,
        }
        if self.receipt_number or self.status not in receipt_statuses:
            return super().save(*args, **kwargs)

        with transaction.atomic():
            self.receipt_number = (
                _next_ota_document_number(self.booking.hotel, "REC")
                if self.booking.source == Booking.Source.OTA
                else _next_document_number(self.booking.hotel, "REC")
            )
            if kwargs.get("update_fields") is not None:
                kwargs["update_fields"] = set(kwargs["update_fields"]) | {"receipt_number"}
            return super().save(*args, **kwargs)


class CoreIntegrationEvent(models.Model):
    """Inbox deduplication for at-least-once Core outbox delivery."""

    event_id = models.UUIDField(unique=True)
    event_type = models.CharField(max_length=64)
    core_business_id = models.PositiveBigIntegerField()
    payload = models.JSONField(default=dict, blank=True)
    processed_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-processed_at"]


class OTABookingNotification(models.Model):
    class EventType(models.TextChoices):
        NEW = "new", "New booking"
        UPDATED = "updated", "Updated booking"
        CANCELLED = "cancelled", "Cancelled booking"

    hotel = models.ForeignKey(
        Hotel, on_delete=models.CASCADE, related_name="ota_notifications"
    )
    booking = models.ForeignKey(
        Booking, on_delete=models.CASCADE, related_name="ota_notifications"
    )
    event_type = models.CharField(max_length=16, choices=EventType.choices)
    body = models.CharField(max_length=225)
    payload = models.JSONField(default=dict, blank=True)
    read = models.BooleanField(default=False)
    is_deleted = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(
                fields=["hotel", "event_type", "read", "created_at"],
                name="ota_noti_hotel_filter_idx",
            )
        ]


class HotelOTABookingAction(models.Model):
    booking = models.ForeignKey(Booking, on_delete=models.CASCADE, related_name="hotel_ota_actions")
    status = models.CharField(max_length=16)
    previous_status = models.CharField(max_length=16, blank=True)
    note = models.TextField(blank=True)
    release_inventory = models.BooleanField(default=True)
    actor_id = models.CharField(max_length=128, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-id"]


class OTABookingFollowUp(models.Model):
    """Current Visit77 follow-up state for an OTA booking.

    This intentionally stores only the latest state.  A history/log table can be
    introduced later without duplicating the booking itself.
    """

    class Status(models.TextChoices):
        PENDING = "pending", "Not contacted yet"
        INFORMED = "informed", "Hotel informed"
        UNREACHABLE = "unreachable", "Hotel unreachable"
        NO_ACTION_REQUIRED = "no_action_required", "No action required"

    class ContactChannel(models.TextChoices):
        PHONE = "phone", "Phone"
        EMAIL = "email", "Email"
        MESSAGE = "message", "Message"
        OTHER = "other", "Other"

    booking = models.OneToOneField(
        Booking,
        on_delete=models.CASCADE,
        related_name="ota_follow_up",
    )
    status = models.CharField(
        max_length=24,
        choices=Status.choices,
        default=Status.PENDING,
        db_index=True,
    )
    note = models.TextField(blank=True)
    contact_channel = models.CharField(
        max_length=16,
        choices=ContactChannel.choices,
        blank=True,
    )
    informed_at = models.DateTimeField(null=True, blank=True)
    informed_by_core_user_id = models.PositiveBigIntegerField(null=True, blank=True)
    updated_by_core_user_id = models.PositiveBigIntegerField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-updated_at", "-id"]


class OTARemittance(models.Model):
    """Settlement summary for one hotel and accounting period."""

    class Status(models.TextChoices):
        ACCRUING = "accruing", "Current week accruing"
        PENDING = "pending", "Pending check"
        CHECKED = "checked", "Checked"
        PAID = "paid", "Paid"
        RECEIVED = "received", "Received"
        FAILED = "failed", "Failed"

    hotel = models.ForeignKey(
        Hotel,
        on_delete=models.PROTECT,
        related_name="ota_remittances",
    )
    period_from = models.DateField()
    period_to = models.DateField()
    currency = models.CharField(max_length=3, default="MMK")
    gross_booking_amount = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    released_held_funds_amount = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    tax_amount = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    service_charge_amount = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    refund_amount = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    commission_excludes_service_charge = models.BooleanField(default=False)
    commission_rate = models.DecimalField(max_digits=7, decimal_places=4, default=5)
    commission_amount = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    net_remittance_amount = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    adjustment_amount = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    adjustment_note = models.TextField(blank=True)
    payment_reference = models.CharField(max_length=255, blank=True)
    payment_receipt = models.FileField(
        upload_to="booking/remittance-receipts/%Y/%m/",
        storage=get_private_document_storage,
        null=True,
        blank=True,
        editable=False,
    )
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.PENDING,
        db_index=True,
    )
    reference = models.CharField(max_length=120, blank=True)
    system_generated = models.BooleanField(default=True)
    historical_backfill = models.BooleanField(default=False)
    checked_at = models.DateTimeField(null=True, blank=True)
    checked_by = models.ForeignKey(
        "OTARemittanceActor", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="checked_remittances",
    )
    paid_at = models.DateTimeField(null=True, blank=True)
    paid_by = models.ForeignKey(
        "OTARemittanceActor", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="paid_remittances",
    )
    received_at = models.DateTimeField(null=True, blank=True)
    received_by = models.ForeignKey(
        "OTARemittanceActor", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="received_remittances",
    )
    processed_by_core_user_id = models.PositiveBigIntegerField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-period_to", "-id"]
        constraints = [
            models.UniqueConstraint(
                fields=["hotel", "period_from", "period_to", "currency"],
                name="uniq_ota_remittance_period_currency",
            )
        ]
        indexes = [
            models.Index(
                fields=["hotel", "period_from", "period_to", "status"],
                name="ota_remit_hotel_period_idx",
            )
        ]


class OTACommissionRate(models.Model):
    package = models.CharField(max_length=24, choices=Hotel.Package.choices, unique=True)
    rate = models.DecimalField(max_digits=7, decimal_places=4, default=5)
    updated_at = models.DateTimeField(auto_now=True)


class OTARemittanceActor(models.Model):
    class Scope(models.TextChoices):
        ADMIN = "admin", "Visit77 admin"
        HOTEL = "hotel", "Hotel"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    scope = models.CharField(max_length=12, choices=Scope.choices)
    hotel = models.ForeignKey(
        Hotel, on_delete=models.CASCADE, null=True, blank=True,
        related_name="remittance_actors",
    )
    name = models.CharField(max_length=150)
    passcode_hash = models.CharField(max_length=255)
    access_rights = models.JSONField(default=list, blank=True)
    is_active = models.BooleanField(default=True, db_index=True)
    removed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["scope", "name", "id"]


class OTARevenueLedger(models.Model):
    class EventType(models.TextChoices):
        BOOKING_COLLECTION = "booking_collection", "Booking collection"
        HELD = "held", "Held fund"
        HELD_RELEASE = "held_release", "Release of held funds"
        REFUND = "refund", "Refund"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    event_key = models.CharField(max_length=180, unique=True)
    hotel = models.ForeignKey(Hotel, on_delete=models.PROTECT, related_name="ota_revenue_ledger")
    booking = models.ForeignKey(Booking, on_delete=models.PROTECT, related_name="ota_revenue_ledger")
    payment = models.ForeignKey(Payment, on_delete=models.PROTECT, related_name="ota_revenue_ledger")
    event_type = models.CharField(max_length=24, choices=EventType.choices, db_index=True)
    gross_amount = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    tax_amount = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    service_charge_amount = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    refund_amount = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    effective_at = models.DateTimeField(db_index=True)
    metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["effective_at", "id"]


class OTARemittanceItem(models.Model):
    remittance = models.ForeignKey(OTARemittance, on_delete=models.CASCADE, related_name="items")
    ledger_entry = models.OneToOneField(OTARevenueLedger, on_delete=models.PROTECT, related_name="remittance_item")
    booking = models.ForeignKey(Booking, on_delete=models.PROTECT, related_name="remittance_items")
    item_type = models.CharField(max_length=24, choices=OTARevenueLedger.EventType.choices)
    gross_amount = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    tax_amount = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    service_charge_amount = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    refund_amount = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    created_at = models.DateTimeField(auto_now_add=True)


class OTARemittanceAuditLog(models.Model):
    remittance = models.ForeignKey(OTARemittance, on_delete=models.CASCADE, related_name="audit_logs")
    action = models.CharField(max_length=32)
    actor = models.ForeignKey(OTARemittanceActor, on_delete=models.SET_NULL, null=True, blank=True)
    actor_name = models.CharField(max_length=150, default="System")
    metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at", "id"]


class CouponCampaign(models.Model):
    title = models.CharField(max_length=160)
    description = models.TextField(blank=True, default="")
    type = models.CharField(max_length=16, default="booking")
    discount_type = models.CharField(max_length=16, choices=[("fixed", "Fixed"), ("percentage", "Percentage")])
    discount_value = models.DecimalField(max_digits=14, decimal_places=2)
    currency = models.CharField(max_length=3)
    max_claim_users = models.PositiveIntegerField(null=True, blank=True)
    quantity_per_user = models.PositiveSmallIntegerField(default=1)
    country_id = models.PositiveBigIntegerField()
    category_id = models.PositiveBigIntegerField(null=True, blank=True)
    state_ids = models.JSONField(default=list, blank=True)
    city_ids = models.JSONField(default=list, blank=True)
    business_ids = models.JSONField(default=list, blank=True)
    audience = models.CharField(max_length=16, choices=[("public", "Public"), ("targeted", "Targeted")], default="public")
    user_ids = models.JSONField(default=list, blank=True)
    start_at = models.DateTimeField()
    end_at = models.DateTimeField()
    publish_at = models.DateTimeField(default=timezone.now)
    banner_image = models.ImageField(upload_to="booking/coupons/banners/", blank=True)
    popup_image = models.ImageField(upload_to="booking/coupons/popups/", blank=True)
    is_active = models.BooleanField(default=True)
    deleted_at = models.DateTimeField(null=True, blank=True, editable=False)


class BookingCoupon(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    code = models.CharField(max_length=32, unique=True)
    campaign = models.ForeignKey(CouponCampaign, on_delete=models.PROTECT, related_name="coupons")
    user_id = models.PositiveBigIntegerField()
    slot = models.PositiveSmallIntegerField()
    booking = models.ForeignKey(Booking, null=True, blank=True, on_delete=models.PROTECT, related_name="reserved_coupons")
    deleted_at = models.DateTimeField(null=True, blank=True)
    used_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["campaign", "user_id", "slot"], name="unique_coupon_user_campaign_slot"),
        ]
        indexes = [models.Index(fields=["user_id", "campaign"])]

# Register hourly models in this existing app (migration and admin discovery).
from booking.hourly_models import (HourlyPackage, HourlyPackageRoomType, HourlyRate,
    HourlyRoom, HourlyClosure, HourlyStay, HourlyReservation)
from booking.hourly_models import HourlyNotification
from booking.notification_models import BookingNotificationDelivery
from booking.pms_charge_models import PMSStayCharge, PMSPaymentOperation
from booking.ota_room_closure_models import OTAPhysicalRoomClosure
