from booking.floor_ordering import floor_sort_key
from booking.room_beds import snapshot_bed_type
from booking.room_views import snapshot_room_views
from django.shortcuts import get_object_or_404
from collections import defaultdict
from io import BytesIO
from datetime import datetime, time, timedelta, timezone as datetime_timezone
from decimal import Decimal
import json
import re
import uuid
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.conf import settings
from django.http import FileResponse, HttpResponse
from django.shortcuts import redirect
from django.db import transaction
from django.db.models import Count, Exists, F, Max, OuterRef, Prefetch, Q
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.utils.text import slugify
from rest_framework import mixins, serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.views import APIView

from booking.room_pricing_views import RoomPricingMixin
from booking.authentication import CoreJWTAuthentication
from booking.booking_services.invoice_charges import (
    InvoiceChargesSerializer,
    ensure_charge_records,
    replace_charge_records,
    sync_hotel_charge_config,
)
from booking.integrations.core import CoreClient, sync_business_from_core, sync_merchant_verification_from_core
from booking.models import AddOn, AddOnTemplate, AddOnTemplateRequest, Booking, BookingRoom, CoreIntegrationEvent, DailyInventory, DailyRate, Guest, GuestIdentityDocument, GuestProfile, Hotel, Invoice, MealPlan, OTABookingFollowUp, OTABookingNotification, OTARemittance, OTARevenueLedger, OTAInvoiceCharge, OTAInventoryClosure, Payment, PhysicalRoom, PhysicalRoomActionHistory, PhysicalRoomBlock, PMSInvoiceCharge, RatePlan, RatePeriod, RoomAssignment, RoomType, RoomTypeMealPlan
from booking.permissions import HasBookingAdminKey, IsCoreRemittanceFinance, IsCoreSuperAdmin
from booking.tasks import create_and_queue_ota_booking_notification, ota_notification_payload, queue_booking_confirmation_notifications
from booking.remittance_services import (
    commission_rate_for, coupon_subsidy_reversal, payment_coupon_subsidy, payment_service_charge, payment_tax,
)

from booking.serializers import (
    AddOnSerializer,
    AddOnTemplateApprovalSerializer,
    AddOnTemplateRejectionSerializer,
    AddOnTemplateRequestSerializer,
    AddOnTemplateSerializer,
    AvailabilitySearchQuerySerializer,
    AdminReservationCreateSerializer,
    AdminMealPlanSerializer,
    BookingCreateSerializer,
    BookingDetailSerializer,
    BookingEstimateSerializer,
    BookingHistorySerializer,
    BookingSerializer,
    booking_invoice_url,
    booking_receipt_url,
    BulkHotelAvailabilityQuerySerializer,
    CheckInConfirmSerializer,
    CheckInFormUpdateSerializer,
    CorePaymentSuccessSerializer,
    CoreEventSerializer,
    DailyInventorySerializer,
    DailyInventoryBulkUpsertSerializer,
    DailyRateSerializer,
    DailyRateBulkUpsertSerializer,
    HotelSerializer,
    InvoiceCreateSerializer,
    InvoiceSerializer,
    decimalize_charge_snapshot,
    OTAInvoiceChargeSerializer,
    GuestIdentityDocumentSerializer,
    GuestIdentityDocumentUploadSerializer,
    GuestSerializer,
    MealPlanSerializer,
    OTAHotelIdsQuerySerializer,
    OTAInventoryClosureSerializer,
    OTAInventoryModeUpdateSerializer,
    OTAInventoryUpdateSerializer,
    OTARoomSelectionUpdateSerializer,
    OTARoomSaleStatusSerializer,
    OTARoomTimelineQuerySerializer,
    PaymentCreateSerializer,
    PaymentSerializer,
    PMSInvoiceChargeSerializer,
    PMSAvailableRoomSearchSerializer,
    PhysicalRoomSerializer,
    PhysicalRoomActionHistorySerializer,
    PhysicalRoomBlockSerializer,
    PublicOTARoomTypeCatalogQuerySerializer,
    PublicOTARoomTypeCatalogSerializer,
    PublicHotelSerializer,
    RatePlanSerializer,
    RatePeriodSerializer,
    RefundCreateSerializer,
    RoomAssignmentCreateSerializer,
    RoomAssignmentSerializer,
    RoomChangeSerializer,
    RoomUnassignmentSerializer,
    RoomBoardQuerySerializer,
    RoomTypeMealPlanSerializer,
    RoomTypeSerializer,
    SingleRoomCheckOutSerializer,
    WalkInBookingCreateSerializer,
    DEFAULT_CANCELLATION_POLICY,
    normalize_cancellation_policy,
)
from booking.services import apply_check_in_invoice_adjustments, availability_for_hotel_with_display, availability_for_hotels, cancel_booking, create_admin_reservation, create_booking, create_invoice, create_walk_in_booking, deprovision_hotel, ensure_daily_inventory_for_room_type, estimate_booking, format_money, reconcile_daily_inventory_for_room_type, record_payment, restore_booking_hold_for_payment, refund_payment, refund_quote as calculate_refund_quote, release_checked_in_booking_inventory, release_checked_in_room_inventory, replace_booking_payment_snapshot, sync_guest_profile, update_reservation_for_check_in, validate_assignment_preferences
from config.response_formatter import success

import logging
logger = logging.getLogger(__name__)


def _collect_unindexed_invoice_adjustments(request_data, nested_adjustments):
    """Pair repeated multipart charge/tax keys, including reused indexes."""
    if not hasattr(request_data, "getlist"):
        return
    for category in ("charges", "taxes"):
        descriptions = request_data.getlist(
            f"invoice_adjustments[{category}][description]"
        )
        amounts = request_data.getlist(
            f"invoice_adjustments[{category}][amount]"
        )
        for index in range(max(len(descriptions), len(amounts))):
            row = nested_adjustments[category].setdefault(index, {})
            if index < len(descriptions):
                row["description"] = descriptions[index]
            if index < len(amounts):
                row["amount"] = amounts[index]

        indexed_fields = {}
        pattern = re.compile(
            rf"^invoice_adjustments\[{category}\]\[(\d+)\]"
            r"\[(description|amount)\]$"
        )
        for key in request_data.keys():
            match = pattern.match(key)
            if not match:
                continue
            base_index = int(match.group(1))
            field = match.group(2)
            values = request_data.getlist(key)
            if len(values) > 1:
                indexed_fields.setdefault(base_index, {})[field] = values

        for base_index, fields in indexed_fields.items():
            descriptions = fields.get("description", [])
            amounts = fields.get("amount", [])
            for offset in range(max(len(descriptions), len(amounts))):
                row = nested_adjustments[category].setdefault(
                    base_index + offset, {}
                )
                if offset < len(descriptions):
                    row["description"] = descriptions[offset]
                if offset < len(amounts):
                    row["amount"] = amounts[offset]


def _is_repeated_indexed_invoice_adjustment(request_data, key):
    """Return true when a multipart indexed field was submitted repeatedly."""
    return (
        hasattr(request_data, "getlist")
        and key.startswith("invoice_adjustments[")
        and len(request_data.getlist(key)) > 1
    )


def _pluralize_day_label(days):
    return "Day" if days == 1 else "Days"


def _pluralize_night_label(nights):
    return "Night" if nights == 1 else "Nights"


def _invoice_pdf_url(request, booking, invoice, paid_invoice_ids):
    path = (
        f"/api/v1/public/bookings/{booking.public_token}/"
        f"invoices/{invoice.id}/pdf/"
    )
    return request.build_absolute_uri(path) if request else path


def _room_history_actor_type(request=None, booking=None):
    if booking and booking.source == Booking.Source.OTA:
        return PhysicalRoomActionHistory.ActorType.OTA
    if request is not None and _core_user_id(request):
        return PhysicalRoomActionHistory.ActorType.HOTEL_ADMIN
    return PhysicalRoomActionHistory.ActorType.SYSTEM


def _room_history_invoice(booking, room, action):
    """Return the invoice changed by this room milestone, if any."""
    if not booking:
        return None
    invoices = list(booking.invoices.prefetch_related("receipts").all())
    if action == PhysicalRoomActionHistory.Action.RESERVED:
        return next((
            invoice for invoice in invoices
            if invoice.invoice_type == Invoice.Type.ROOM_BOOKING
            and invoice.status != Invoice.Status.VOID
        ), None)
    previous_action = {
        PhysicalRoomActionHistory.Action.CHECKED_IN: PhysicalRoomActionHistory.Action.RESERVED,
        PhysicalRoomActionHistory.Action.CHECKED_OUT: PhysicalRoomActionHistory.Action.CHECKED_IN,
    }.get(action)
    if not previous_action:
        return None
    previous_event = PhysicalRoomActionHistory.objects.filter(
        physical_room=room,
        booking=booking,
        action=previous_action,
    ).order_by("-created_at", "-id").first()
    cutoff = previous_event.created_at if previous_event else booking.created_at
    now = timezone.now()
    candidates = []
    for invoice in invoices:
        if invoice.status == Invoice.Status.VOID:
            continue
        activity_times = [invoice.issued_at, invoice.updated_at]
        activity_times.extend(
            payment.created_at
            for payment in invoice.receipts.all()
            if payment.receipt_number
        )
        relevant_times = [
            activity_time for activity_time in activity_times
            if cutoff < activity_time <= now
        ]
        if relevant_times:
            candidates.append((max(relevant_times), invoice))
    return max(candidates, key=lambda item: (item[0], str(item[1].id)))[1] if candidates else None


def _record_room_history(
    room, action, *, request=None, booking=None, block=None,
    old_status="", new_status="", note="", metadata=None,
):
    event_metadata = dict(metadata or {})
    history_invoice = _room_history_invoice(booking, room, action)
    if history_invoice:
        # Internal snapshot used to keep the invoice link tied to the event.
        # The serializer intentionally omits this key from the public metadata.
        event_metadata["_history_invoice_id"] = str(history_invoice.id)
    if request is not None:
        actor_name = request.headers.get("X-Core-User-Name", "").strip()
        actor_email = request.headers.get("X-Core-User-Email", "").strip()
        user = getattr(request, "user", None)
        if user is not None and getattr(user, "is_authenticated", False):
            get_full_name = getattr(user, "get_full_name", None)
            if callable(get_full_name):
                actor_name = actor_name or get_full_name().strip()
            actor_email = actor_email or str(getattr(user, "email", "") or "").strip()
            actor_name = actor_name or actor_email or str(getattr(user, "username", "") or "").strip()
        if actor_name:
            event_metadata.setdefault("actor_name", actor_name)
        if actor_email:
            event_metadata.setdefault("actor_email", actor_email)
    return PhysicalRoomActionHistory.objects.create(
        physical_room=room,
        booking=booking,
        block=block,
        action=action,
        actor_type=_room_history_actor_type(request=request, booking=booking),
        actor_core_user_id=_core_user_id(request) if request is not None else None,
        old_status=old_status or "",
        new_status=new_status or "",
        note=note or "",
        metadata=event_metadata,
    )


def _record_booking_room_assignments(booking, request, action):
    assignments = RoomAssignment.objects.filter(
        booking_room__booking=booking,
        released_at__isnull=True,
    ).select_related("physical_room")
    for assignment in assignments:
        room = assignment.physical_room
        _record_room_history(
            room,
            action,
            request=request,
            booking=booking,
            old_status=(
                PhysicalRoom.Status.VACANT
                if action == PhysicalRoomActionHistory.Action.CHECKED_IN
                else room.status
            ),
            new_status=room.status,
            note=booking.special_request,
            metadata={
                "assignment_id": assignment.id,
                "check_in": str(booking.check_in),
                "check_out": str(booking.check_out),
                "booking_source": booking.source,
            },
        )


def _check_in_readiness(booking):
    booking = Booking.objects.prefetch_related(
        "rooms__assignments__physical_room",
        "guests__identity_documents",
        "payments",
    ).get(pk=booking.pk)
    missing = []
    guests = list(booking.guests.all())
    primary_guest = next((guest for guest in guests if guest.is_primary), None)
    if not primary_guest:
        missing.append("primary_guest")

    unassigned = []
    non_vacant = []
    for room in booking.rooms.all():
        assignments = [item for item in room.assignments.all() if item.released_at is None]
        if len(assignments) < room.quantity:
            unassigned.append({"booking_room_id": room.id, "quantity_unassigned": room.quantity - len(assignments)})
        non_vacant.extend(
            assignment.physical_room.room_number
            for assignment in assignments
            if assignment.physical_room.status != PhysicalRoom.Status.VACANT
        )
    if unassigned:
        missing.append("room_assignments")
    if non_vacant:
        missing.append("assigned_rooms_not_vacant")
    if booking.amount_paid <= 0:
        payment_status = "unpaid"
    elif booking.amount_paid >= booking.grand_total:
        payment_status = "paid"
    else:
        payment_status = "partially_paid"
    return {
        "guest_information_complete": primary_guest is not None,
        # Identity numbers and uploaded identity photos are currently optional.
        "identity_information_complete": True,
        # Backward-compatible field retained for existing mobile clients.
        "identity_documents_complete": True,
        "all_rooms_assigned": not unassigned,
        "assigned_rooms_vacant": not non_vacant,
        "payment_status": payment_status,
        "can_check_in": not missing and booking.status == Booking.Status.CONFIRMED,
        "missing_fields": missing,
        "unassigned_booking_rooms": unassigned,
        "non_vacant_room_numbers": non_vacant,
    }


def _require_physical_room_pms_booking(booking):
    """Reject individual-room PMS workflows for count-inventory bookings."""
    from booking.pms_room_access import require_pms_booking
    require_pms_booking(booking)
    if booking.inventory_mode != Hotel.InventoryMode.PHYSICAL_ROOM:
        raise ValidationError({
            "inventory_mode": (
                "Physical-room PMS operations require the booking to use "
                "physical_room inventory mode."
            )
        })


def _payment_summary(booking):
    amount_due = max(booking.grand_total - booking.amount_paid, 0)
    return {
        "currency": booking.currency,
        "room_total": booking.room_total,
        "add_on_total": booking.add_on_total,
        "service_charge_total": booking.service_charge_total,
        "tax_total": booking.tax_total,
        "discount_total": booking.discount_total,
        "grand_total": booking.price_before_coupon,
        "amount_paid": booking.amount_paid,
        "amount_due": amount_due,
        "payment_status": (
            "paid" if amount_due == 0
            else "partially_paid" if booking.amount_paid > 0
            else "unpaid"
        ),
        "transaction_url": f"/api/v1/admin/bookings/{booking.id}/payment/",
        "payment_types": ["deposit", "balance", "full_payment"],
    }


class PublicAvailabilityView(APIView):
    permission_classes = [AllowAny]

    def get(self, request, core_business_id):
        hotel = Hotel.objects.filter(core_business_id=core_business_id, is_active=True).first()
        if not hotel or not hotel.public_booking_enabled:
            raise NotFound("Hotel is not available in the booking engine.")
        check_in = parse_date(request.query_params.get("check_in", ""))
        check_out = parse_date(request.query_params.get("check_out", ""))
        if not check_in or not check_out:
            raise ValidationError({"dates": "check_in and check_out are required in YYYY-MM-DD format."})
        results = availability_for_hotel_with_display(
            hotel,
            check_in,
            check_out,
            int(request.query_params.get("adults", 1)),
            int(request.query_params.get("children", 0)),
            request.query_params.get("guest_market", "local"),
            request.query_params.get("display_currency") or None,
            str(request.query_params.get("ignore_occupancy", "false")).lower()
            == "true",
        )
        return success({"hotel": PublicHotelSerializer(hotel).data, "room_types": results})


class PublicHotelMealPlanView(APIView):
    """List guest-selectable hotel meal plans independently of room types."""

    permission_classes = [AllowAny]

    def get(self, request, core_business_id):
        hotel = Hotel.objects.filter(core_business_id=core_business_id, is_active=True).first()
        if not hotel:
            raise NotFound("Hotel is not available in the booking engine.")
        plans = hotel.meal_plans.filter(core_active=True).order_by("name", "id")
        return success({
            "hotel": PublicHotelSerializer(hotel).data,
            "meal_plans": MealPlanSerializer(plans, many=True).data,
        })


class PublicOTARoomTypeCatalogView(APIView):
    """List OTA-selected room types without calculating date availability."""

    permission_classes = [AllowAny]

    def get(self, request, core_business_id):
        query = PublicOTARoomTypeCatalogQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        hotel = Hotel.objects.filter(
            core_business_id=core_business_id,
            is_active=True,
            package__in=[Hotel.Package.OTA, Hotel.Package.OTA_PMS],
        ).first()
        if not hotel or not hotel.public_booking_enabled:
            raise NotFound("OTA hotel is not available in the booking engine.")

        room_type_filters = {
            "hotel": hotel,
            "booking_enabled": True,
            "core_active": True,
            "rate_plans__is_active": True,
        }
        if hotel.inventory_mode == Hotel.InventoryMode.PHYSICAL_ROOM:
            room_type_filters.update({
                "physical_rooms__is_active": True,
                "physical_rooms__ota_enabled": True,
                "physical_rooms__ota_sale_open": True,
            })
        room_types = list(
            RoomType.objects.filter(**room_type_filters).annotate(
                ota_enabled_room_count=Count(
                    "physical_rooms",
                    filter=Q(
                        physical_rooms__is_active=True,
                        physical_rooms__ota_enabled=True,
                        physical_rooms__ota_sale_open=True,
                    ),
                    distinct=True,
                ),
                ota_open_room_count=Count(
                    "physical_rooms",
                    filter=Q(
                        physical_rooms__is_active=True,
                        physical_rooms__ota_enabled=True,
                        physical_rooms__ota_sale_open=True,
                    ),
                    distinct=True,
                ),
            ).select_related("hotel").prefetch_related(
                "meal_plan_links", "meal_plan_links__meal_plan", "price_discounts", "seasonal_rates", "upcoming_rates",
                Prefetch(
                    "rate_plans",
                    queryset=RatePlan.objects.filter(is_active=True).order_by("guest_market", "code", "id"),
                    to_attr="ota_catalog_rate_plans",
                ),
            ).distinct().order_by("name", "id")
        )
        if hotel.inventory_mode == Hotel.InventoryMode.ROOM_TYPE_COUNT:
            for room_type in room_types:
                room_type.ota_enabled_room_count = room_type.room_type_count_inventory
                room_type.ota_open_room_count = room_type.room_type_count_inventory
        context = {
            "request": request,
            "guest_market": query.validated_data.get("guest_market"),
            "display_currency": query.validated_data.get("display_currency"),
            "hotel_meal_plans": list(hotel.meal_plans.filter(core_active=True).order_by("name", "id")),
        }
        return success({
            "hotel": PublicHotelSerializer(hotel).data,
            "meal_plans": MealPlanSerializer(context["hotel_meal_plans"], many=True).data,
            "room_types": PublicOTARoomTypeCatalogSerializer(
                room_types,
                many=True,
                context=context,
            ).data,
            "availability_calculated": False,
            "availability_url": f"/api/v1/public/hotels/{core_business_id}/availability/",
        })


class PublicHotelRoomTypeCatalogView(APIView):
    """List every active room type and identify whether it is currently OTA-bookable."""

    permission_classes = [AllowAny]

    def get(self, request, core_business_id=None):
        if core_business_id is None:
            try:
                core_business_id = int(request.query_params.get("business_id", ""))
            except (TypeError, ValueError):
                raise ValidationError({"business_id": "A valid business_id is required."})
        query = PublicOTARoomTypeCatalogQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        hotel = Hotel.objects.filter(core_business_id=core_business_id, is_active=True).first()
        if not hotel:
            raise NotFound("Hotel is not available in the booking engine.")

        room_types = list(
            RoomType.objects.filter(hotel=hotel, core_active=True)
            .annotate(
                ota_enabled_room_count=Count(
                    "physical_rooms",
                    filter=Q(
                        physical_rooms__is_active=True,
                        physical_rooms__ota_enabled=True,
                    ),
                    distinct=True,
                ),
                ota_open_room_count=Count(
                    "physical_rooms",
                    filter=Q(
                        physical_rooms__is_active=True,
                        physical_rooms__ota_enabled=True,
                        physical_rooms__ota_sale_open=True,
                    ),
                    distinct=True,
                ),
            )
            .select_related("hotel")
            .prefetch_related(
                "meal_plan_links", "meal_plan_links__meal_plan", "price_discounts", "seasonal_rates", "upcoming_rates",
                Prefetch(
                    "rate_plans",
                    queryset=RatePlan.objects.filter(is_active=True).order_by("guest_market", "code", "id"),
                    to_attr="ota_catalog_rate_plans",
                ),
            )
            .order_by("name", "id")
        )
        context = {
            "request": request,
            "guest_market": query.validated_data.get("guest_market"),
            "display_currency": query.validated_data.get("display_currency"),
            "hotel_meal_plans": list(hotel.meal_plans.filter(core_active=True).order_by("name", "id")),
        }
        return success({
            "hotel": PublicHotelSerializer(hotel).data,
            "meal_plans": MealPlanSerializer(context["hotel_meal_plans"], many=True).data,
            "room_types": PublicOTARoomTypeCatalogSerializer(room_types, many=True, context=context).data,
            "availability_calculated": False,
            "availability_url": f"/api/v1/public/hotels/{core_business_id}/availability/",
        })


class PublicGlobalAvailabilityView(APIView):
    permission_classes = [AllowAny]

    def get(self, request):
        serializer = AvailabilitySearchQuerySerializer(data=request.query_params)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        hotels = Hotel.objects.filter(
            is_active=True,
            room_types__booking_enabled=True,
            room_types__core_active=True,
            room_types__rate_plans__is_active=True,
            room_types__rate_plans__guest_market__in=[data["guest_market"], RatePlan.GuestMarket.ALL],
        ).exclude(access_snapshot__public_booking_enabled=False).distinct().order_by("id")
        query = data.get("q", "")
        if query:
            hotels = hotels.filter(Q(name__icontains=query) | Q(slug__icontains=query) | Q(address__icontains=query))
        hotels = list(hotels)
        availability = availability_for_hotels(
            hotels,
            data["check_in"],
            data["check_out"],
            data["adults"],
            data["children"],
            data["guest_market"],
            data.get("display_currency"),
        )
        available_hotels = [hotel for hotel in hotels if availability.get(hotel.id)]
        total = len(available_hotels)
        start = (data["page"] - 1) * data["page_size"]
        end = start + data["page_size"]
        page_hotels = available_hotels[start:end]
        results = [
            {
                "hotel": PublicHotelSerializer(hotel).data,
                "room_types": availability[hotel.id],
            }
            for hotel in page_hotels
        ]
        return success({
            "results": results,
            "pagination": {
                "page": data["page"],
                "page_size": data["page_size"],
                "total": total,
                "total_pages": (total + data["page_size"] - 1) // data["page_size"],
                "has_next": end < total,
                "has_previous": data["page"] > 1,
            },
        })


class AdminAvailableHotelIdsView(APIView):
    permission_classes = [HasBookingAdminKey]

    def post(self, request):
        serializer = BulkHotelAvailabilityQuerySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        hotels = list(
            Hotel.objects.filter(
                core_business_id__in=data["business_ids"],
                is_active=True,
                package__in=[Hotel.Package.OTA, Hotel.Package.OTA_PMS],
                room_types__booking_enabled=True,
                room_types__core_active=True,
                room_types__rate_plans__is_active=True,
                room_types__rate_plans__guest_market__in=[
                    data["guest_market"],
                    RatePlan.GuestMarket.ALL,
                ],
            ).exclude(access_snapshot__public_booking_enabled=False).distinct().order_by("id")
        )
        availability = availability_for_hotels(
            hotels,
            data["check_in"],
            data["check_out"],
            data["adults"],
            data["children"],
            data["guest_market"],
        )
        return success({
            "available_business_ids": [
                hotel.core_business_id
                for hotel in hotels
                if availability.get(hotel.id)
            ],
        })


class AdminOTAHotelIdsView(APIView):
    permission_classes = [HasBookingAdminKey]

    def post(self, request):
        serializer = OTAHotelIdsQuerySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        base_filter = Q(
            package__in=[Hotel.Package.OTA, Hotel.Package.OTA_PMS],
            inventory_mode=Hotel.InventoryMode.ROOM_TYPE_COUNT,
        ) | Q(
            package__in=[Hotel.Package.OTA, Hotel.Package.OTA_PMS],
            inventory_mode=Hotel.InventoryMode.PHYSICAL_ROOM,
            room_types__physical_rooms__is_active=True,
            room_types__physical_rooms__ota_enabled=True,
            room_types__physical_rooms__ota_sale_open=True,
            room_types__physical_rooms__status__in=[
                PhysicalRoom.Status.VACANT,
                PhysicalRoom.Status.OCCUPIED,
                PhysicalRoom.Status.CLEANING,
            ],
        )
        ota_business_ids = list(
            Hotel.objects.filter(
                core_business_id__in=serializer.validated_data["business_ids"],
                is_active=True,
                room_types__booking_enabled=True,
                room_types__core_active=True,
                room_types__rate_plans__is_active=True,
            ).filter(
                Q(access_snapshot__public_booking_enabled__isnull=True)
                | ~Q(access_snapshot__public_booking_enabled=False),
            ).filter(base_filter)
            .order_by("core_business_id")
            .values_list("core_business_id", flat=True)
            .distinct()
        )
        return success({"ota_business_ids": ota_business_ids})


class PublicBookingCreateView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = [CoreJWTAuthentication]

    @transaction.atomic
    def post(self, request):
        data = request.data.dict() if hasattr(request.data, "dict") else request.data.copy()
        nested_guests = {}
        nested_rooms = {}
        identity_photos = {}
        guest_field_pattern = re.compile(
            r"^guests?\[(\d+)\]\[(?:['\"])?([a-zA-Z_][a-zA-Z0-9_]*)(?:['\"])?\]$"
        )
        room_field_pattern = re.compile(
            r"^rooms?\[(\d+)\]\[(?:['\"])?([a-zA-Z_][a-zA-Z0-9_]*)(?:['\"])?\]$"
        )
        room_preference_field_pattern = re.compile(
            r"^rooms?\[(\d+)\]\[(?:['\"])?preferences(?:['\"])?\]"
            r"\[(?:['\"])?([a-zA-Z_][a-zA-Z0-9_]*)(?:['\"])?\]$"
        )
        for key, value in request.data.items():
            match = guest_field_pattern.match(key)
            if match:
                index = int(match.group(1))
                field = match.group(2)
                if field in {"photo", "identity_photo"}:
                    if key in request.FILES:
                        identity_photos[index] = request.FILES[key]
                    continue
                nested_guests.setdefault(index, {})[field] = value
                continue

            room_preference_match = room_preference_field_pattern.match(key)
            if room_preference_match:
                index = int(room_preference_match.group(1))
                field = room_preference_match.group(2)
                nested_rooms.setdefault(index, {}).setdefault("preferences", {})[field] = value
                continue

            room_match = room_field_pattern.match(key)
            if room_match:
                index = int(room_match.group(1))
                field = room_match.group(2)
                if field in {"preferences", "meal_plan_ids"} and isinstance(value, str):
                    try:
                        value = json.loads(value)
                    except (TypeError, ValueError):
                        raise ValidationError({key: "Must be valid JSON."})
                    if field == "meal_plan_ids" and not isinstance(value, list):
                        raise ValidationError({key: "Must be a JSON list."})
                nested_rooms.setdefault(index, {})[field] = value

        if nested_guests:
            indexes = sorted(nested_guests)
            if indexes != list(range(len(indexes))):
                raise ValidationError({"guests": "Guest indexes must start at 0 and be consecutive."})
            data["guests"] = [nested_guests[index] for index in indexes]
        if nested_rooms:
            indexes = sorted(nested_rooms)
            if indexes != list(range(len(indexes))):
                raise ValidationError({"rooms": "Room indexes must start at 0 and be consecutive."})
            data["rooms"] = [nested_rooms[index] for index in indexes]

        for field in ("rooms", "guests", "add_ons", "coupon_ids", "coupon_codes"):
            raw_value = data.get(field)
            if isinstance(raw_value, str):
                try:
                    data[field] = json.loads(raw_value)
                except (TypeError, ValueError):
                    raise ValidationError({field: "Must be valid JSON when using multipart/form-data."})

        serializer = BookingCreateSerializer(data=data)
        serializer.is_valid(raise_exception=True)
        try:
            booking_data = {
                **serializer.validated_data,
                "source": Booking.Source.OTA,
                "source_name": "OTA",
                "booked_by_core_user_id": (
                    request.user.id if request.user and request.user.is_authenticated else None
                ),
            }
            booking, created = create_booking(booking_data, request.headers.get("Idempotency-Key"))
        except Hotel.DoesNotExist:
            raise NotFound("Hotel is not available in the booking engine.")
        if created and identity_photos:
            created_guests = list(booking.guests.order_by("id"))
            guests_data = serializer.validated_data.get("guests") or []
            for index, file in identity_photos.items():
                if index >= len(created_guests):
                    raise ValidationError({f"guest[{index}][photo]": "Guest index does not exist."})
                guest_data = guests_data[index]
                GuestIdentityDocument.objects.create(
                    guest=created_guests[index],
                    document_type=GuestIdentityDocument.DocumentType.IDENTITY_PHOTO,
                    document_number=(
                        guest_data.get("identity_number")
                        or guest_data.get("nrc_number")
                        or guest_data.get("passport_number")
                        or ""
                    ),
                    file=file,
                )
        response_status = status.HTTP_201_CREATED if created else status.HTTP_200_OK
        return success(
            BookingSerializer(booking).data,
            extra_dict={"created": created},
            status_code=response_status,
            status=response_status,
        )


class PublicBookingEstimateView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = [CoreJWTAuthentication]

    def post(self, request):
        serializer = BookingEstimateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            return success(estimate_booking({
                **serializer.validated_data,
                "booked_by_core_user_id": request.user.id if request.user.is_authenticated else None,
            }))
        except Hotel.DoesNotExist:
            raise NotFound("Hotel is not available in the booking engine.")


class PublicBookingDetailView(APIView):
    permission_classes = [AllowAny]

    def get(self, request, public_token):
        booking = Booking.objects.filter(public_token=public_token).select_related("hotel").prefetch_related("rooms__nights", "guests", "add_ons", "payments").first()
        if not booking:
            raise NotFound("Booking not found.")
        data = BookingSerializer(booking, context={"request": request}).data
        if booking.source == Booking.Source.HOURLY:
            from booking.hourly_services import session_display_fields
            stay = booking.hourly_stay
            data.update(session_display_fields(stay.start_at, stay.end_at, booking.hotel))
            data.update(rate_type=stay.rate_snapshot['rate_type'],
                        duration_hours=(stay.end_at - stay.start_at).total_seconds() / 3600)
        return success(data)


class PublicReceiptPDFView(APIView):
    permission_classes = [AllowAny]

    def get(self, request, public_token, payment_id):
        payment = Payment.objects.filter(
            id=payment_id,
            booking__public_token=public_token,
            receipt_number__isnull=False,
        ).first()
        if not payment:
            raise NotFound("Receipt not found.")
        from booking.booking_services.receipt import ensure_receipt_pdf
        payment = ensure_receipt_pdf(payment)
        return FileResponse(
            payment.receipt_pdf.open("rb"),
            content_type="application/pdf",
            as_attachment=False,
            filename=f"{payment.receipt_number}.pdf",
        )


class AdminReceiptDetailView(APIView):
    permission_classes = [HasBookingAdminKey]
    business_scoped = True

    def get(self, request, receipt_id):
        if request.booking_core_business_id is None:
            raise PermissionDenied("X-Booking-Business-ID is required.")
        payment = Payment.objects.select_related(
            "booking__hotel", "invoice"
        ).prefetch_related(
            "invoice__receipts", "invoice__lines"
        ).filter(
            id=receipt_id,
            receipt_number__isnull=False,
            booking__hotel__core_business_id=request.booking_core_business_id,
        ).first()
        if not payment:
            raise NotFound("Receipt not found.")

        invoice_serializer = InvoiceSerializer(
            payment.invoice, context={"request": request}
        )
        receipts = [
            item for item in payment.invoice.receipts.all()
            if item.receipt_number and item.status in {
                Payment.Status.PAID,
                Payment.Status.PARTIALLY_REFUNDED,
                Payment.Status.REFUNDED,
                Payment.Status.REVERSED,
            }
        ]
        receipts.sort(
            key=lambda item: (
                item.paid_at or item.created_at, item.created_at, str(item.id),
            )
        )
        payment_index = next(
            index for index, item in enumerate(receipts) if item.pk == payment.pk
        )
        previous_receipt = receipts[payment_index - 1] if payment_index else None
        snapshot = payment.receipt_snapshot or {}
        booking_snapshot = snapshot.get("booking") or {}
        guest_snapshot = snapshot.get("guest") or {}
        invoice_snapshot = snapshot.get("invoice") or {}
        booking = payment.booking
        hotel = booking.hotel
        data = invoice_serializer.receipt_summary(payment)
        data.update({
            "booking": {
                "id": booking_snapshot.get("id") or str(booking.id),
                "booking_code": (
                    booking_snapshot.get("booking_code") or booking.booking_code
                ),
                "reservation_code": (
                    booking_snapshot.get("reservation_code")
                    or booking.reservation_code
                ),
                "source": booking_snapshot.get("source") or booking.source,
                "check_in": (
                    booking_snapshot.get("check_in")
                    or booking.check_in.isoformat()
                ),
                "check_out": (
                    booking_snapshot.get("check_out")
                    or booking.check_out.isoformat()
                ),
                "nights": booking_snapshot.get("nights", booking.nights),
            },
            "hotel": {
                "core_business_id": (
                    booking_snapshot.get("core_business_id")
                    or hotel.core_business_id
                ),
                "name": booking_snapshot.get("hotel_name") or hotel.name,
                "address": booking_snapshot.get("hotel_address") or "",
                "phone": booking_snapshot.get("hotel_phone") or "",
                "email": booking_snapshot.get("hotel_email") or "",
                "cover_image_url": (
                    booking_snapshot.get("hotel_cover_image_url")
                    or hotel.cover_image_url
                ),
            },
            "guest": {
                "name": guest_snapshot.get("name") or booking.contact_name,
                "phone": guest_snapshot.get("phone") or booking.contact_phone,
                "email": guest_snapshot.get("email") or booking.contact_email,
                "billing_address": guest_snapshot.get("billing_address") or "",
            },
            "invoice": {
                "id": str(payment.invoice_id),
                "invoice_number": (
                    snapshot.get("invoice_number")
                    or payment.invoice.invoice_number
                ),
                "currency": snapshot.get("currency") or payment.currency,
                "grand_total": invoice_snapshot.get("invoice_total") or 0,
            },
            "previous_receipt_summary": (
                invoice_serializer.receipt_summary(previous_receipt)
                if previous_receipt else None
            ),
            "pending_charge_groups": invoice_serializer.receipt_pending_charge_groups(
                payment, previous_receipt
            ),
        })
        return success(data)


class PublicInvoicePDFView(APIView):
    permission_classes = [AllowAny]

    def get(self, request, public_token, invoice_id):
        invoice = Invoice.objects.filter(
            id=invoice_id,
            booking__public_token=public_token,
        ).first()
        if not invoice:
            raise NotFound("Invoice not found.")
        from booking.booking_services.receipt import build_invoice_snapshot, render_invoice_pdf
        snapshot = build_invoice_snapshot(invoice)
        return FileResponse(
            BytesIO(render_invoice_pdf(snapshot)),
            content_type="application/pdf",
            as_attachment=False,
            filename=f"{invoice.invoice_number}.pdf",
        )


class MyBookingHistoryView(APIView):
    authentication_classes = [CoreJWTAuthentication]
    permission_classes = [IsAuthenticated]

    def get(self, request):
        queryset = Booking.objects.filter(
            booked_by_core_user_id=request.user.id, hidden_from_my_bookings=False,
            status__in=[
                Booking.Status.CONFIRMED, Booking.Status.CHECKED_IN,
                Booking.Status.CHECKED_OUT, Booking.Status.CANCELED,
            ],
        ).filter(Exists(Payment.objects.filter(
            booking_id=OuterRef("pk"),
            status__in=[Payment.Status.PAID, Payment.Status.PARTIALLY_REFUNDED, Payment.Status.REFUNDED],
        ))).select_related("hotel").prefetch_related(
            "rooms__nights", "rooms__assignments__physical_room", "guests",
            "add_ons", "payments", "invoices__lines", "invoices__receipts",
        )
        source = request.query_params.get("source")
        if source:
            if source not in Booking.Source.values:
                raise ValidationError({"source": f"Use one of: {', '.join(Booking.Source.values)}."})
            queryset = queryset.filter(source=source)
        booking_status = request.query_params.get("status")
        if booking_status:
            if booking_status not in Booking.Status.values:
                raise ValidationError({"status": f"Use one of: {', '.join(Booking.Status.values)}."})
            queryset = queryset.filter(status=booking_status)
        bookings = list(queryset.order_by("-created_at", "-id"))
        history_status = request.query_params.get("history_status")
        if history_status:
            allowed_history_statuses = {"active", "upcoming", "completed", "cancelled", "pending"}
            if history_status not in allowed_history_statuses:
                raise ValidationError({
                    "history_status": (
                        "Use one of: active, upcoming, completed, cancelled, pending."
                    ),
                })
            bookings = [
                booking for booking in bookings
                if BookingHistorySerializer.get_history_status(booking) == history_status
            ]
        return success({
            "count": len(bookings),
            "bookings": BookingHistorySerializer(bookings, many=True).data,
        })


class MyBookingHistoryDeleteView(APIView):
    authentication_classes = [CoreJWTAuthentication]
    permission_classes = [IsAuthenticated]

    def delete(self, request, booking_id):
        updated = Booking.objects.filter(
            pk=booking_id, booked_by_core_user_id=request.user.id,
        ).update(hidden_from_my_bookings=True)
        if not updated:
            raise NotFound("Booking not found.")
        return HttpResponse(status=204)


class OTARevenueView(APIView):
    permission_classes = [HasBookingAdminKey]
    business_scoped = True

    @staticmethod
    def _hotel_timezone(booking):
        try:
            return ZoneInfo(booking.hotel.timezone or "Asia/Yangon")
        except ZoneInfoNotFoundError:
            return ZoneInfo("Asia/Yangon")

    @classmethod
    def _stay_datetimes(cls, booking):
        hotel_timezone = cls._hotel_timezone(booking)
        checkin_at = datetime.combine(
            booking.check_in,
            booking.hotel.check_in_time or time(12, 0),
            tzinfo=hotel_timezone,
        )
        checkout_at = datetime.combine(
            booking.check_out,
            booking.hotel.check_out_time or time(12, 0),
            tzinfo=hotel_timezone,
        )
        return checkin_at, checkout_at

    @staticmethod
    def _policy_type(booking):
        snapshot = booking.cancellation_policy_snapshot or {}
        if snapshot.get("type"):
            policies = [snapshot["type"]]
        else:
            policies = [
                policy.get("type")
                for policy in snapshot.values()
                if isinstance(policy, dict) and policy.get("type")
            ]
        policies = ["full_refund" if value == "free_full_refund" else value for value in policies]
        unique = set(policies)
        if unique == {"non_refundable"}:
            return "non_refundable"
        if len(unique) == 1:
            return policies[0]
        if unique:
            return "mixed_refundable"
        # An unknown/legacy policy remains held to avoid premature payout.
        return "refundable"

    def get(self, request):
        core_business_id = getattr(request, "booking_core_business_id", None)
        if not core_business_id:
            raise ValidationError({"core_business_id": "X-Booking-Business-ID is required."})

        revenue_status = str(request.query_params.get("status", "all")).strip().lower()
        if revenue_status not in {"all", "available", "held", "refunded"}:
            raise ValidationError({"status": "Use all, available, held, or refunded."})

        date_from = request.query_params.get("date_from") or request.query_params.get("from")
        date_to = request.query_params.get("date_to") or request.query_params.get("to")
        parsed_from = parse_date(date_from) if date_from else None
        parsed_to = parse_date(date_to) if date_to else None
        if date_from and not parsed_from:
            raise ValidationError({"date_from": "Use YYYY-MM-DD format."})
        if date_to and not parsed_to:
            raise ValidationError({"date_to": "Use YYYY-MM-DD format."})
        if parsed_from and parsed_to and parsed_from > parsed_to:
            raise ValidationError({"date_to": "Must be on or after date_from."})

        booking_search = str(
            request.query_params.get("search")
            or request.query_params.get("booking_code")
            or request.query_params.get("booking_id")
            or ""
        ).strip()

        raw_limit = request.query_params.get("limit")
        raw_offset = request.query_params.get("offset")
        try:
            limit = int(raw_limit) if raw_limit not in (None, "") else None
            offset = int(raw_offset) if raw_offset not in (None, "") else 1
        except (TypeError, ValueError) as exc:
            raise ValidationError({"pagination": "limit and offset must be integers."}) from exc
        if limit is not None and limit <= 0:
            raise ValidationError({"limit": "Must be greater than 0."})
        if offset < 1:
            raise ValidationError({"offset": "Must be greater than or equal to 1."})
        if raw_offset not in (None, "") and limit is None:
            raise ValidationError({"limit": "limit is required when offset is provided."})

        paid_statuses = [
            Payment.Status.PAID,
            Payment.Status.PARTIALLY_REFUNDED,
            Payment.Status.REFUNDED,
        ]
        hotel = Hotel.objects.filter(core_business_id=core_business_id).only("core_snapshot").first()
        hotel_cancellation_policy = normalize_cancellation_policy(
            ((hotel.core_snapshot or {}).get("hotel_cancellation_policy") if hotel else None)
            or DEFAULT_CANCELLATION_POLICY
        )
        queryset = (
            Booking.objects.filter(
                hotel__core_business_id=core_business_id,
                source=Booking.Source.OTA,
                payments__status__in=paid_statuses,
                payments__invoice__charge_scope=Invoice.ChargeScope.OTA,
                payments__invoice__invoice_type=Invoice.Type.ROOM_BOOKING,
            )
            .select_related("hotel")
            .prefetch_related(
                "rooms",
                Prefetch(
                    "ota_revenue_ledger",
                    queryset=OTARevenueLedger.objects.exclude(event_type=OTARevenueLedger.EventType.REFUND),
                    to_attr="ota_settlement_entries",
                ),
                Prefetch(
                    "payments",
                    queryset=Payment.objects.filter(
                        status__in=paid_statuses,
                        invoice__charge_scope=Invoice.ChargeScope.OTA,
                        invoice__invoice_type=Invoice.Type.ROOM_BOOKING,
                    ).select_related("invoice"),
                    to_attr="ota_revenue_payments",
                ),
            )
            .distinct()
        )
        if parsed_from:
            queryset = queryset.filter(check_in__gte=parsed_from)
        if parsed_to:
            queryset = queryset.filter(check_in__lte=parsed_to)
        if booking_search:
            booking_lookup = (
                Q(booking_code__icontains=booking_search)
                | Q(reference__icontains=booking_search)
            )
            try:
                booking_lookup |= Q(id=uuid.UUID(booking_search))
            except (ValueError, AttributeError, TypeError):
                pass
            queryset = queryset.filter(booking_lookup)

        now = timezone.now()
        records = []
        totals = {
            "gross_amount": Decimal("0"),
            "booking_collection": Decimal("0"),
            "released_held_funds": Decimal("0"),
            "tax_excluded_from_commission": Decimal("0"),
            "service_charge_excluded_from_commission": Decimal("0"),
            "service_charge_amount": Decimal("0"),
            "held_amount": Decimal("0"),
            "available_amount": Decimal("0"),
            "refunded_amount": Decimal("0"),
            "remaining_amount": Decimal("0"),
        }
        for booking in queryset.order_by("-created_at", "-id"):
            payments = booking.ota_revenue_payments
            policy_type = self._policy_type(booking)
            checkin_at, checkout_at = self._stay_datetimes(booking)

            # Refundable advance payments leave Held Fund at hotel-local
            # check-in date 00:00, independently of the configured check-in hour.
            release_at = datetime.combine(
                booking.check_in, time.min, tzinfo=self._hotel_timezone(booking)
            )
            ledger_by_payment = {}
            for entry in booking.ota_settlement_entries:
                ledger_by_payment.setdefault(entry.payment_id, {})[entry.event_type] = entry
            gross_amount = refunded_amount = held_amount = available_amount = Decimal("0")
            released_amount = booking_collection = allocated_tax = allocated_service_charge = Decimal("0")
            for payment in payments:
                ledger = ledger_by_payment.get(payment.id, {})
                collection = ledger.get(OTARevenueLedger.EventType.BOOKING_COLLECTION)
                release = ledger.get(OTARevenueLedger.EventType.HELD_RELEASE)
                hold = ledger.get(OTARevenueLedger.EventType.HELD)
                entry = collection or release or hold
                subsidy = Decimal(str(entry.metadata.get("coupon_subsidy_amount", 0))) if entry else payment_coupon_subsidy(payment)
                reversal = coupon_subsidy_reversal(payment, subsidy)
                gross = payment.amount + subsidy
                refund = payment.refunded_amount + reversal
                remaining = max(gross - refund, Decimal("0"))
                gross_amount += gross
                refunded_amount += refund

                was_held = settings.HELD_FUND_CALCULATION and (
                    hold or (
                        policy_type != "non_refundable"
                        and payment.paid_at
                        and payment.paid_at.astimezone(self._hotel_timezone(booking)).date() < booking.check_in
                    )
                )
                if not (collection or release) and was_held and now < release_at:
                    held_amount += remaining
                    continue
                available_amount += remaining
                if not collection and (release or was_held):
                    released_amount += gross
                else:
                    booking_collection += gross
                allocated_tax += entry.tax_amount if entry else payment_tax(payment)
                allocated_service_charge += entry.service_charge_amount if entry else payment_service_charge(payment)

            remaining_amount = available_amount + held_amount
            if remaining_amount == 0 and refunded_amount > 0:
                status_value = "refunded"
            else:
                status_value = "held" if held_amount else "available"
            latest_paid_at = max((payment.paid_at for payment in payments if payment.paid_at), default=None)
            for key, value in {
                "gross_amount": gross_amount,
                "booking_collection": booking_collection,
                "released_held_funds": released_amount,
                "tax_excluded_from_commission": allocated_tax,
                "service_charge_amount": allocated_service_charge,
                "held_amount": held_amount,
                "available_amount": available_amount,
                "refunded_amount": refunded_amount,
                "remaining_amount": remaining_amount,
            }.items():
                totals[key] += value

            if revenue_status != "all" and status_value != revenue_status:
                continue
            records.append({
                "booking_id": str(booking.id),
                "booking_code": booking.booking_code,
                "paid_at": latest_paid_at,
                "check_in": booking.check_in,
                "check_out": booking.check_out,
                "check_in_time": booking.hotel.check_in_time,
                "check_out_time": booking.hotel.check_out_time,
                "hotel_timezone": booking.hotel.timezone,
                "checkin_at": checkin_at,
                "checkout_at": checkout_at,
                "checkin_at_utc": checkin_at.astimezone(datetime_timezone.utc),
                "checkout_at_utc": checkout_at.astimezone(datetime_timezone.utc),
                "held_release_at": release_at if settings.HELD_FUND_CALCULATION else None,
                "currency": booking.currency,
                "policy_type": policy_type,
                "status": status_value,
                "gross_amount": f"{gross_amount:.2f}",
                "held_amount": f"{held_amount:.2f}",
                "available_amount": f"{available_amount:.2f}",
                "refunded_amount": f"{refunded_amount:.2f}",
                "remaining_amount": f"{remaining_amount:.2f}",
                "settlement_status": booking.settlement_status,
            })

        total_count = len(records)
        if limit is not None:
            start = (offset - 1) * limit
            paginated_records = records[start:start + limit]
            total_pages = (total_count + limit - 1) // limit
        else:
            paginated_records = records
            total_pages = 1 if total_count else 0
        rate = commission_rate_for(hotel) if hotel else Decimal("5.00")
        commissionable = max(
            totals["booking_collection"] + totals["released_held_funds"]
            - totals["tax_excluded_from_commission"]
            - totals["service_charge_excluded_from_commission"],
            Decimal("0"),
        )
        totals["commission_rate"] = rate
        totals["commission"] = commissionable * rate / Decimal("100")
        totals["net_available"] = (
            totals["booking_collection"] + totals["released_held_funds"]
            - totals["commission"] - totals["refunded_amount"]
        )
        return success({
            "count": total_count,
            "returned_count": len(paginated_records),
            "limit": limit,
            "offset": offset,
            "total_pages": total_pages,
            "currency": records[0]["currency"] if records else "MMK",
            "hotel_cancellation_policy": hotel_cancellation_policy,
            "totals": {key: f"{value:.2f}" for key, value in totals.items()},
            "records": paginated_records,
        })


def _guest_source_values(source):
    if source == "ota":
        return [Booking.Source.OTA]
    if source == "pms":
        return [Booking.Source.PMS]
    if source in [None, "", "all"]:
        return None
    raise ValidationError({"source": "Use all, ota, or pms."})


def _guest_source_label(booking):
    return booking.source


def _guest_stay_payload(guest):
    booking = guest.booking
    rooms = []
    for booking_room in booking.rooms.all():
        active_assignments = [
            assignment for assignment in booking_room.assignments.all()
            if assignment.released_at is None
        ]
        all_assignments = list(booking_room.assignments.all())
        displayed_assignments = active_assignments or all_assignments
        rooms.append({
            "booking_room_id": booking_room.id,
            "room_type_id": booking_room.room_type_id,
            "room_type_name": booking_room.room_type.name,
            "quantity": booking_room.quantity,
            "physical_rooms": [{
                "id": assignment.physical_room_id,
                "core_physical_room_id": assignment.physical_room.core_physical_room_id,
                "room_number": assignment.physical_room.room_number,
                "building": assignment.physical_room.building,
                "floor": assignment.physical_room.floor,
            } for assignment in displayed_assignments],
        })
    return {
        "guest_id": guest.id,
        "booking_id": str(booking.id),
        "booking_code": booking.booking_code,
        "status": booking.status,
        "source": _guest_source_label(booking),
        "booking_source": booking.source,
        "check_in": booking.check_in,
        "check_out": booking.check_out,
        "nights": booking.nights,
        "guest": {
            "name": guest.name,
            "phone": guest.phone,
            "email": guest.email,
            "nationality": guest.nationality,
            "is_primary": guest.is_primary,
        },
        "rooms": rooms,
        "currency": booking.currency,
        "grand_total": booking.price_before_coupon,
        "created_at": booking.created_at,
    }


def _hotel_guest_profile_queryset(hotel):
    return GuestProfile.objects.filter(hotel=hotel).prefetch_related(
        Prefetch(
            "stay_guests",
            queryset=Guest.objects.select_related("booking").prefetch_related(
                "booking__rooms__room_type",
                "booking__rooms__assignments__physical_room",
            ).order_by("-booking__created_at", "-id"),
        )
    )


class HotelGuestListView(APIView):
    permission_classes = [HasBookingAdminKey]
    business_scoped = True

    def get(self, request):
        core_business_id = getattr(request, "booking_core_business_id", None)
        if not core_business_id:
            raise ValidationError({"core_business_id": "X-Booking-Business-ID is required."})
        hotel = Hotel.objects.filter(core_business_id=core_business_id, is_active=True).first()
        if not hotel:
            raise NotFound("Hotel is not synced in the booking engine.")
        source = request.query_params.get("source", "all").strip().lower()
        source_values = _guest_source_values(source)
        queryset = _hotel_guest_profile_queryset(hotel)
        if source_values:
            queryset = queryset.filter(stay_guests__booking__source__in=source_values).distinct()
        search = request.query_params.get("search", "").strip()
        if search:
            queryset = queryset.filter(
                Q(name__icontains=search)
                | Q(phone__icontains=search)
                | Q(email__icontains=search)
                | Q(stay_guests__booking__rooms__assignments__physical_room__room_number__icontains=search)
            ).distinct()

        profiles = []
        today = timezone.localdate()
        for profile in queryset.order_by("name", "id"):
            stays = [
                guest for guest in profile.stay_guests.all()
                if not source_values or guest.booking.source in source_values
            ]
            current = next((
                guest for guest in stays
                if guest.booking.status == Booking.Status.CHECKED_IN
                or (
                    guest.booking.status == Booking.Status.CONFIRMED
                    and guest.booking.check_in <= today < guest.booking.check_out
                )
            ), None)
            profiles.append({
                "id": profile.id,
                "name": profile.name,
                "phone": profile.phone,
                "email": profile.email,
                "possible_duplicate": profile.possible_duplicate,
                "sources": sorted({_guest_source_label(guest.booking) for guest in stays}),
                "current_stay": _guest_stay_payload(current) if current else None,
                "stay_history_count": sum(
                    guest.booking.status == Booking.Status.CHECKED_OUT for guest in stays
                ),
                "booking_count": len(stays),
            })
        return success({
            "source": source,
            "count": len(profiles),
            "guests": profiles,
        })


class HotelGuestStayHistoryView(APIView):
    permission_classes = [HasBookingAdminKey]
    business_scoped = True

    def get(self, request, profile_id):
        core_business_id = getattr(request, "booking_core_business_id", None)
        if not core_business_id:
            raise ValidationError({"core_business_id": "X-Booking-Business-ID is required."})
        source = request.query_params.get("source", "all").strip().lower()
        source_values = _guest_source_values(source)
        hotel = Hotel.objects.filter(core_business_id=core_business_id, is_active=True).first()
        if not hotel:
            raise NotFound("Hotel is not synced in the booking engine.")
        profile = _hotel_guest_profile_queryset(hotel).filter(id=profile_id).first()
        if not profile:
            raise NotFound("Guest profile was not found for this hotel.")
        stays = [
            guest for guest in profile.stay_guests.all()
            if not source_values or guest.booking.source in source_values
        ]
        payloads = [_guest_stay_payload(guest) for guest in stays]
        return success({
            "guest": {
                "id": profile.id,
                "name": profile.name,
                "phone": profile.phone,
                "email": profile.email,
                "possible_duplicate": profile.possible_duplicate,
            },
            "source": source,
            "current_stays": [item for item in payloads if item["status"] == Booking.Status.CHECKED_IN],
            "upcoming_stays": [item for item in payloads if item["status"] == Booking.Status.CONFIRMED],
            "stay_history": [item for item in payloads if item["status"] == Booking.Status.CHECKED_OUT],
            "other_bookings": [item for item in payloads if item["status"] not in [
                Booking.Status.CHECKED_IN, Booking.Status.CONFIRMED, Booking.Status.CHECKED_OUT,
            ]],
        })


class PublicStayBillView(APIView):
    permission_classes = [AllowAny]

    def get(self, request, public_token):
        booking = Booking.objects.filter(public_token=public_token).select_related("hotel").prefetch_related(
            "invoices__lines", "invoices__receipts",
        ).first()
        if not booking:
            raise NotFound("Booking not found.")
        return success({
            "booking_id": str(booking.id),
            "booking_code": booking.booking_code,
            "booking_reference": booking.reference,
            "stay_status": booking.status,
            "currency": booking.currency,
            "invoices": InvoiceSerializer(booking.invoices.all(), many=True).data,
        })


class PublicDemoPaymentView(APIView):
    permission_classes = [AllowAny]

    @transaction.atomic
    def post(self, request, public_token):
        if not settings.DEMO_PAYMENT_ENABLED:
            raise NotFound("Demo payment is not available.")

        booking = (
            Booking.objects
            .select_for_update()
            .filter(public_token=public_token)
            .select_related("hotel")
            .first()
        )

        if not booking:
            raise NotFound("Booking not found.")

        existing = (
            booking.payments
            .filter(
                provider=Payment.Provider.DEMO,
                status=Payment.Status.PAID,
            )
            .order_by("-created_at")
            .first()
        )

        if existing and booking.status == Booking.Status.CONFIRMED:
            if (
                booking.source == Booking.Source.OTA
                and not booking.ota_notifications.filter(
                    event_type=OTABookingNotification.EventType.NEW,
                ).exists()
            ):
                booking_id = str(booking.id)
                transaction.on_commit(
                    lambda: create_and_queue_ota_booking_notification(
                        booking_id, "new"
                    )
                )
            return success(
                {
                    "booking": BookingSerializer(booking).data,
                    "payment": PaymentSerializer(existing).data,
                },
                extra_dict={"duplicate": True},
            )

        if booking.status not in Booking.PAYMENT_PENDING_STATUSES:
            raise ValidationError(
                f"A booking in status '{booking.status}' cannot be demo-paid."
            )

        amount_due = booking.grand_total - booking.amount_paid

        payment = record_payment(
            booking,
            {
                "provider": Payment.Provider.DEMO,
                "provider_reference": f"DEMO-{booking.reference}",
                "status": Payment.Status.PAID,
                "amount": amount_due,
                "metadata": {
                    "demo": True,
                },
            },
        )

        booking.refresh_from_db()

        # Send confirmation email only after successful DB commit
        if booking.status == Booking.Status.CONFIRMED:
            booking_id = str(booking.id)
            transaction.on_commit(
                lambda: queue_booking_confirmation_notifications(booking_id)
            )

            # def send_booking_notifications():
            #     send_booking_confirmation_email_task.delay(booking_id)
            #     send_booking_confirmation_sms_task.delay(booking_id)

            # transaction.on_commit(send_booking_notifications)
            # transaction.on_commit(
            #     lambda: send_booking_confirmation_email_task(
            #         booking_id
            #     )
            # )

        return success(
            {
                "booking": BookingSerializer(booking).data,
                "payment": PaymentSerializer(payment).data,
            },
            extra_dict={"duplicate": False},
            status_code=status.HTTP_201_CREATED,
            status=status.HTTP_201_CREATED,
        )

class PublicZeroBalanceConfirmView(APIView):
    permission_classes = [AllowAny]

    @transaction.atomic
    def post(self, request, public_token):
        booking = get_object_or_404(
            Booking.objects.select_for_update().select_related("hotel"),
            public_token=public_token,
        )
        if booking.source != Booking.Source.OTA or booking.grand_total != 0:
            raise ValidationError("Only a zero-total OTA booking can use this confirmation.")
        existing = booking.payments.filter(
            status=Payment.Status.PAID, amount=0,
        ).first()
        if booking.status == Booking.Status.CONFIRMED and existing:
            return success(BookingSerializer(booking, context={"request": request}).data)
        if booking.status not in Booking.PAYMENT_PENDING_STATUSES:
            raise ValidationError(f"A booking in status '{booking.status}' cannot be confirmed.")

        invoice = booking.invoices.filter(
            charge_scope=Invoice.ChargeScope.OTA,
        ).exclude(status=Invoice.Status.VOID).order_by("issued_at", "id").first()
        if invoice is None or invoice.total != 0 or invoice.balance != 0:
            raise ValidationError("The booking does not have a zero-balance invoice.")
        record_payment(booking, {
            "invoice_id": invoice.pk,
            "provider": Payment.Provider.COUPON if invoice.coupon_discount_amount else Payment.Provider.OTHER,
            "amount": Decimal("0"),
            "_confirm_zero_balance": True,
            "metadata": {"source": "user_zero_balance_confirmation"},
        })
        booking.refresh_from_db()
        booking_id = str(booking.pk)
        transaction.on_commit(
            lambda: queue_booking_confirmation_notifications(booking_id), robust=True,
        )
        return success(BookingSerializer(booking, context={"request": request}).data)


class PublicAYAPaymentView(APIView):
    permission_classes = [AllowAny]

    def post(self, request, public_token):
        booking = Booking.objects.filter(public_token=public_token).select_related("hotel").first()
        if not booking:
            raise NotFound("Booking not found.")
        if booking.status not in Booking.PAYMENT_PENDING_STATUSES:
            raise ValidationError(f"A booking in status '{booking.status}' cannot start AYA payment.")

        amount_due = booking.grand_total - booking.amount_paid
        if amount_due <= 0:
            raise ValidationError("This booking has no outstanding payment amount.")

        if booking.currency == "MMK" and amount_due != amount_due.to_integral_value():
            raise ValidationError("The booking balance must be a whole MMK amount for AYA payment.")

        # Compare-and-set prevents a checkout retry from downgrading a payment
        # already confirmed by a concurrent webhook.
        updated = Booking.objects.filter(pk=booking.pk,
            status__in=Booking.PAYMENT_PENDING_STATUSES).update(
                status=Booking.Status.WAITING_PAYMENT, updated_at=timezone.now())
        booking.refresh_from_db()
        if not updated:
            raise ValidationError(f"A booking in status '{booking.status}' cannot start AYA payment.")

        checkout = CoreClient().post("direct-booking/hotel-bookings/aya-checkout/", {
            "business_id": booking.hotel.core_business_id,
            "booking_id": str(booking.id),
            "booking_public_token": str(booking.public_token),
            "amount": int(amount_due),
            "currency": booking.currency,
            "description": f"Visit77 hotel booking payment for {booking.hotel.name}",
            "customer_name": booking.contact_name,
            "customer_phone": booking.contact_phone,
            "customer_email": booking.contact_email,
            "channel": request.data.get("channel") or "",
            "method": request.data.get("method") or "",
        })
        booking.refresh_from_db()
        return success({
            "booking": BookingSerializer(booking).data,
            "checkout": checkout,
        })


class CorePaymentSuccessView(APIView):
    permission_classes = [HasBookingAdminKey]

    @transaction.atomic
    def post(self, request):
        serializer = CorePaymentSuccessSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        query = Q()

        if data.get("booking_id"):
            query &= Q(id=data["booking_id"])

        if data.get("booking_public_token"):
            query &= Q(public_token=data["booking_public_token"])

        booking = (
            Booking.objects
            .select_for_update()
            .filter(query)
            .select_related("hotel")
            .first()
        )

        if not booking:
            raise NotFound("Booking not found.")

        if booking.hotel.core_business_id != data["business_id"]:
            raise ValidationError(
                "Booking does not belong to the supplied business."
            )

        existing = (
            booking.payments
            .filter(
                provider=Payment.Provider.AYA,
                provider_reference=data["payment_reference"],
                status=Payment.Status.PAID,
            )
            .order_by("-created_at")
            .first()
        )

        # Duplicate Core webhook:
        # payment was already processed, so do NOT send email again.
        if existing:
            booking.refresh_from_db()

            return success(
                {
                    "booking": BookingSerializer(booking).data,
                    "payment": PaymentSerializer(existing).data,
                },
                extra_dict={
                    "duplicate": True,
                },
            )

        reconcile = data["reconcile"]
        if booking.status not in Booking.PAYMENT_PENDING_STATUSES and not (
            reconcile and booking.status == Booking.Status.EXPIRED
        ):
            raise ValidationError(
                f"A booking in status '{booking.status}' "
                "cannot be marked paid by Core."
            )

        if reconcile:
            if booking.source not in [Booking.Source.OTA, Booking.Source.HOURLY] or data["currency"] != booking.currency:
                raise ValidationError("Verified payment does not match the OTA booking currency.")
            if booking.status == Booking.Status.EXPIRED or (
                booking.hold_expires_at and booking.hold_expires_at <= timezone.now()
            ):
                if booking.source == Booking.Source.HOURLY:
                    from booking.hourly_services import restore_hourly_hold
                    restore_hourly_hold(booking)
                else:
                    restore_booking_hold_for_payment(booking)

        payment_payload = data["payment"] or {}

        payment = record_payment(
            booking,
            {
                "provider": Payment.Provider.AYA,
                "provider_reference": data["payment_reference"],
                "status": Payment.Status.PAID,
                "amount": data["amount"],
                "metadata": {
                    "source": "visit77_core_aya_reconcile" if reconcile else "visit77_core_aya_webhook",
                    "core_payment": payment_payload,
                    "aya": data.get("aya") or {},
                },
            },
        )

        booking.refresh_from_db()

        #
        # Send only after DB transaction is successfully committed.
        #
        # Also send booking CONFIRMATION only if payment logic has
        # actually moved the booking to CONFIRMED.
        #
        if booking.status == Booking.Status.CONFIRMED and booking.source != Booking.Source.HOURLY:
            booking_id = str(booking.id)
            transaction.on_commit(
                lambda: queue_booking_confirmation_notifications(booking_id)
            )

            # def send_booking_notifications():
            #     send_booking_confirmation_email_task.delay(booking_id)
            #     send_booking_confirmation_sms_task.delay(booking_id)

            # transaction.on_commit(send_booking_notifications)

            # transaction.on_commit(
            #     lambda: send_booking_confirmation_email_task.delay(
            #         booking_id
            #     )
            # )

        return success(
            {
                "booking": BookingSerializer(booking).data,
                "payment": PaymentSerializer(payment).data,
            },
            extra_dict={
                "duplicate": False,
            },
            status_code=status.HTTP_201_CREATED,
            status=status.HTTP_201_CREATED,
        )

class PublicHotelAddOnsView(APIView):
    permission_classes = [AllowAny]

    def get(self, request, core_business_id):
        hotel = Hotel.objects.filter(core_business_id=core_business_id, is_active=True).first()
        if not hotel:
            raise NotFound("Hotel is not available in the booking engine.")
        add_ons = AddOn.objects.filter(hotel=hotel, is_active=True).order_by("name", "id")
        return success(AddOnSerializer(add_ons, many=True).data)


class AddOnTemplateView(APIView):
    permission_classes = [HasBookingAdminKey]
    business_scoped = True

    def get(self, request):
        templates = AddOnTemplate.objects.filter(status=AddOnTemplate.Status.PUBLISHED).order_by("code", "-version", "-id")
        latest = {}
        for template in templates:
            latest.setdefault(template.code, template)
        return success(AddOnTemplateSerializer(latest.values(), many=True).data)


class PMSAvailableRoomSearchView(APIView):
    """Search assignable PMS rooms and group them for the multi-room form."""

    permission_classes = [HasBookingAdminKey]
    business_scoped = True

    @staticmethod
    def _natural_room_number(value):
        return tuple(
            int(part) if part.isdigit() else part.lower()
            for part in re.split(r"(\d+)", value or "")
        )

    @staticmethod
    def _room_details(room):
        snapshot = room.core_snapshot or {}
        room_type_snapshot = room.room_type.core_snapshot or {}
        beds = snapshot.get("beds") or []
        bed_types = [
            bed.get("bed_type") for bed in beds
            if isinstance(bed, dict) and bed.get("bed_type")
        ]
        room_view = snapshot.get("room_view") or snapshot.get("view")
        room_standard = snapshot.get("room_standard") or room_type_snapshot.get("room_standard")
        return {
            "id": room.id,
            "physical_room_id": room.id,
            "core_physical_room_id": room.core_physical_room_id,
            "room_number": room.room_number,
            "building_id": room.core_building_id,
            "building": room.building,
            "floor_id": room.core_floor_id,
            "floor": room.floor,
            "operational_status": room.status,
            # Room standard is owned by the room type in Core, but repeating it
            # here keeps each selectable physical-room card self-contained.
            "room_standard": room_standard,
            "room_standard_id": (
                room_standard.get("id") if isinstance(room_standard, dict) else None
            ),
            "extra_bed_available": bool(snapshot.get("extra_bed_available", False)),
            "extra_bed_quantity": int(snapshot.get("extra_bed_quantity") or 0),
            "beds": beds,
            "bed_type": snapshot.get("bed_type") or (bed_types[0] if bed_types else None),
            "bed_types": bed_types,
            "room_view": room_view,
            "room_views": snapshot.get("room_views") or ([room_view] if room_view else []),
            "bath_type": snapshot.get("bath_type"),
            "bath_types": snapshot.get("bath_types") or ([snapshot.get("bath_type")] if snapshot.get("bath_type") else []),
            "room_area": snapshot.get("room_area"),
            "area_unit": snapshot.get("area_unit"),
            "size_sqft": snapshot.get("size_sqft") or (
                snapshot.get("room_area") if snapshot.get("area_unit") == "sqft" else None
            ),
        }

    @staticmethod
    def _effective_plan_price(plan, dates):
        overrides = {
            row.stay_date: row
            for row in DailyRate.objects.filter(rate_plan=plan, stay_date__in=dates)
        }
        periods = list(RatePeriod.objects.filter(
            rate_plan=plan,
            is_active=True,
            start_date__lte=dates[-1],
        ).filter(Q(end_date__isnull=True) | Q(end_date__gte=dates[0])).order_by("-start_date", "-id"))
        nightly = []
        for day in dates:
            rule = overrides.get(day) or next((
                period for period in periods
                if period.start_date <= day and (period.end_date is None or period.end_date >= day)
            ), None)
            nightly.append({
                "date": day.isoformat(),
                "price": rule.base_price if rule else plan.base_price,
            })
        return nightly

    @staticmethod
    def _plan_for(room_type, guest_market):
        plans = RatePlan.objects.filter(
            room_type=room_type,
            is_active=True,
            guest_market__in=[guest_market, RatePlan.GuestMarket.ALL],
        )
        return (
            plans.filter(guest_market=guest_market, is_default=True).order_by("id").first()
            or plans.filter(guest_market=RatePlan.GuestMarket.ALL, is_default=True).order_by("id").first()
            or plans.filter(guest_market=guest_market).order_by("id").first()
            or plans.filter(guest_market=RatePlan.GuestMarket.ALL).order_by("id").first()
        )

    def get(self, request):
        serializer = PMSAvailableRoomSearchSerializer(data=request.query_params)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        core_business_id = getattr(request, "booking_core_business_id", None)
        if not core_business_id:
            raise ValidationError({"core_business_id": "X-Booking-Business-ID is required."})
        hotel = Hotel.objects.filter(core_business_id=core_business_id, is_active=True).first()
        if not hotel:
            raise NotFound("Hotel is not synced in the booking engine.")
        if (
            hotel.package not in [Hotel.Package.FREE, Hotel.Package.PMS, Hotel.Package.OTA_PMS]
            and not hotel.direct_booking_trial_active
        ):
            raise PermissionDenied("Available-room search requires a PMS or OTA + PMS package, or an active PMS trial.")

        check_in, check_out = data["check_in"], data["check_out"]
        selected_ids = set(data["selected_room_ids"])
        current_room = None
        if data.get("current_room_id"):
            current_room = PhysicalRoom.objects.select_related("room_type").filter(
                id=data["current_room_id"], hotel=hotel, is_active=True,
            ).first()
            if not current_room:
                raise ValidationError({"current_room_id": "Current room does not belong to this hotel."})
            from booking.pms_room_access import require_pms_room
            require_pms_room(current_room)
            selected_ids.add(current_room.id)

        overlapping_ids = RoomAssignment.objects.filter(
            released_at__isnull=True,
            booking_room__booking__status__in=[
                Booking.Status.PENDING_PAYMENT, Booking.Status.WAITING_PAYMENT,
                Booking.Status.CONFIRMED,
                Booking.Status.CHECKED_IN,
            ],
            booking_room__booking__check_in__lt=check_out,
            booking_room__booking__check_out__gt=check_in,
        ).values_list("physical_room_id", flat=True)
        blocked_ids = PhysicalRoomBlock.objects.filter(
            is_active=True,
            start_date__lt=check_out,
            end_date__gte=check_in,
        ).values_list("physical_room_id", flat=True)
        rooms = PhysicalRoom.objects.filter(
            hotel=hotel,
            is_active=True,
            room_type__booking_enabled=True,
            room_type__core_active=True,
        ).exclude(
            status=PhysicalRoom.Status.OUT_OF_SERVICE,
        ).exclude(
            id__in=selected_ids,
        ).exclude(
            id__in=overlapping_ids,
        ).exclude(
            id__in=blocked_ids,
        ).select_related("room_type")
        from booking.pms_room_access import hourly_room_ids
        rooms = rooms.exclude(pk__in=hourly_room_ids())
        if data["workflow"] == "check_in":
            rooms = rooms.filter(status=PhysicalRoom.Status.VACANT)

        adults, children = data["adults"], data["children"]
        rooms = list(rooms)
        available_guest_capacity = sum(
            max(room.room_type.max_occupancy, 0)
            for room in rooms
        )
        if available_guest_capacity < adults + children:
            rooms = []
        dates = [check_in + timedelta(days=offset) for offset in range((check_out - check_in).days)]

        current_plan = None
        if data.get("current_rate_plan_id"):
            current_plan = RatePlan.objects.filter(
                id=data["current_rate_plan_id"], room_type__hotel=hotel, is_active=True,
            ).first()
            if not current_plan:
                raise ValidationError({"current_rate_plan_id": "Current rate plan does not belong to this hotel."})
            if current_room and current_plan.room_type_id != current_room.room_type_id:
                raise ValidationError({
                    "current_rate_plan_id": "Current rate plan must belong to the current room type."
                })
        elif current_room:
            current_plan = self._plan_for(current_room.room_type, data["guest_market"])
        current_total = None
        if current_plan:
            current_total = sum(
                (item["price"] for item in self._effective_plan_price(current_plan, dates)),
                Decimal("0"),
            )

        grouped = {}
        for room in rooms:
            plan = self._plan_for(room.room_type, data["guest_market"])
            if not plan:
                continue
            nightly = self._effective_plan_price(plan, dates)
            total = sum((item["price"] for item in nightly), Decimal("0"))
            same_type = bool(current_room and room.room_type_id == current_room.room_type_id)
            same_price = current_total is not None and total == current_total
            priority = 0 if same_type and same_price else 1
            key = (priority, room.room_type_id, plan.id)
            group = grouped.setdefault(key, {
                "priority": "same_type_same_price" if priority == 0 else "other",
                "room_type": {
                    "id": room.room_type_id,
                    "core_room_type_id": room.room_type.core_room_type_id,
                    "name": room.room_type.name,
                    "cover_image_url": room.room_type.cover_image_url,
                    "max_adults": room.room_type.max_adults,
                    "max_children": room.room_type.max_children,
                    "max_occupancy": room.room_type.max_occupancy,
                    "breakfast": RoomTypeSerializer().get_breakfast(room.room_type),
                },
                "rate_plan": {
                    "id": plan.id,
                    "name": plan.name,
                    "guest_market": plan.guest_market,
                    "currency": plan.currency,
                },
                "nightly_prices": nightly,
                "total_price": total,
                "rooms": [],
            })
            group["rooms"].append(self._room_details(room))

        groups = list(grouped.values())
        for group in groups:
            group["rooms"].sort(key=lambda room: (
                room["building"], room["floor"], self._natural_room_number(room["room_number"]), room["id"],
            ))
            group["room_count"] = len(group["rooms"])
        groups.sort(key=lambda group: (
            0 if group["priority"] == "same_type_same_price" else 1,
            group["room_type"]["name"].lower(),
            group["total_price"],
        ))
        return success({
            "criteria": {
                "check_in": check_in,
                "check_out": check_out,
                "adults": adults,
                "children": children,
                "guest_market": data["guest_market"],
                "workflow": data["workflow"],
                "current_room_id": data.get("current_room_id"),
                "current_rate_plan_id": current_plan.id if current_plan else None,
                "excluded_selected_room_ids": sorted(selected_ids),
            },
            "total_rooms": sum(group["room_count"] for group in groups),
            "groups": groups,
        })


class OTARoomSelectionView(APIView):
    permission_classes = [HasBookingAdminKey]
    business_scoped = True

    @staticmethod
    def _total_booking_count(hotel, timeline_status="all"):
        today = timezone.localdate()
        live_statuses = [
            Booking.Status.PENDING_PAYMENT, Booking.Status.WAITING_PAYMENT,
            Booking.Status.CONFIRMED,
            Booking.Status.CHECKED_IN,
        ]
        visible_statuses = [
            Booking.Status.CONFIRMED,
            Booking.Status.CHECKED_IN,
            Booking.Status.CHECKED_OUT,
        ]
        queryset = Booking.objects.filter(
            hotel=hotel,
            source=Booking.Source.OTA,
            status__in=visible_statuses,
        )
        if hotel.inventory_mode == Hotel.InventoryMode.ROOM_TYPE_COUNT:
            # Count-mode records exist at BookingRoom/RoomType level and do
            # not require physical-room assignments.
            queryset = queryset.filter(
                inventory_mode=Hotel.InventoryMode.ROOM_TYPE_COUNT,
                rooms__room_type__hotel=hotel,
            )
        else:
            # Physical-mode selection only displays OTA bookings assigned to
            # an active physical room. Do not mix unassigned/count-mode
            # records into this mode's total.
            queryset = queryset.filter(
                inventory_mode=Hotel.InventoryMode.PHYSICAL_ROOM,
                rooms__assignments__physical_room__hotel=hotel,
                rooms__assignments__physical_room__is_active=True,
            )
        active_today = Q(
            status__in=live_statuses,
            check_in__lte=today,
            check_out__gt=today,
        )
        upcoming = Q(status__in=live_statuses, check_in__gt=today)
        if timeline_status == "active_today":
            queryset = queryset.filter(active_today)
        elif timeline_status == "upcoming":
            queryset = queryset.filter(upcoming)
        elif timeline_status == "past":
            queryset = queryset.exclude(active_today | upcoming)
        return queryset.distinct().count()

    @staticmethod
    def _hotel(request):
        core_business_id = getattr(request, "booking_core_business_id", None)
        if not core_business_id:
            raise ValidationError({"core_business_id": "X-Booking-Business-ID is required."})
        hotel = Hotel.objects.filter(core_business_id=core_business_id, is_active=True).first()
        if not hotel:
            raise NotFound("Hotel is not synced in the booking engine.")
        if (
            hotel.package not in [Hotel.Package.OTA, Hotel.Package.OTA_PMS]
            and not hotel.direct_booking_trial_active
        ):
            raise PermissionDenied("OTA room selection is only available for OTA or OTA + PMS packages.")
        return hotel

    @staticmethod
    def _room_card_details(room):
        snapshot = room.core_snapshot or {}
        room_type_snapshot = room.room_type.core_snapshot or {}
        beds = snapshot.get("beds") or room_type_snapshot.get("beds") or []
        bed_types = [
            bed.get("bed_type")
            for bed in beds
            if isinstance(bed, dict) and bed.get("bed_type")
        ]
        room_views = snapshot_room_views(snapshot)
        room_view = (
            snapshot.get("room_view")
            or snapshot.get("view")
            or (room_views[0] if room_views else None)
        )
        if not room_view:
            type_room_views = snapshot_room_views(room_type_snapshot)
            room_view = (
                room_type_snapshot.get("room_view")
                or room_type_snapshot.get("view")
                or (type_room_views[0] if type_room_views else None)
            )
            room_views = type_room_views
        if not room_views and room_view:
            room_views = [room_view]
        room_area = snapshot.get("room_area")
        if room_area is None:
            room_area = snapshot.get("size_sqft")
        if room_area is None:
            room_area = room_type_snapshot.get("room_area") or room_type_snapshot.get("size_sqft")
        area_unit = snapshot.get("area_unit") or room_type_snapshot.get("area_unit")
        room_standard = snapshot.get("room_standard") or room_type_snapshot.get("room_standard")
        return {
            "room_type": {
                "id": room.room_type_id,
                "core_room_type_id": room.room_type.core_room_type_id,
                "name": room.room_type.name,
            },
            "room_type_name": room.room_type.name,
            "room_standard": room_standard,
            "room_standard_id": (
                room_standard.get("id") if isinstance(room_standard, dict) else None
            ),
            "beds": beds,
            "bed_type": snapshot_bed_type(snapshot) or snapshot_bed_type(room_type_snapshot),
            "bed_types": bed_types,
            "room_view": room_view,
            "room_views": room_views,
            "room_area": room_area,
            "area_unit": area_unit,
            "size_sqft": (
                snapshot.get("size_sqft")
                or room_type_snapshot.get("size_sqft")
                or (room_area if area_unit == "sqft" else None)
            ),
            "room_area_text": (
                f"{room_area} {area_unit}"
                if room_area is not None and area_unit
                else None
            ),
        }

    @staticmethod
    def _ota_only_payload(hotel, timeline_status="all", request=None):
        today = timezone.localdate()
        room_types = list(hotel.room_types.filter(
            core_active=True,
            booking_enabled=True,
            room_price_setup=True,
        ).order_by("name", "id"))
        inventory_today = {
            row.room_type_id: row
            for row in DailyInventory.objects.filter(
                room_type__in=room_types,
                stay_date=today,
            )
        }
        physical_totals = dict(PhysicalRoom.objects.filter(
            hotel=hotel,
            room_type__in=room_types,
            is_active=True,
        ).values("room_type_id").annotate(
            total=Count("id"),
        ).values_list("room_type_id", "total"))
        closures_by_room_type = defaultdict(list)
        for closure in OTAInventoryClosure.objects.filter(
            room_type__in=room_types,
            reopened_at__isnull=True,
        ).filter(
            Q(end_date__gte=today) | Q(
                closure_mode=OTAInventoryClosure.ClosureMode.CLOSE_NOW,
                end_date__isnull=True,
            ),
        ).order_by("start_date", "end_date", "id"):
            closures_by_room_type[closure.room_type_id].append({
                "id": closure.id,
                "start_date": str(closure.start_date),
                "end_date": str(closure.end_date) if closure.end_date else None,
                "closure_mode": closure.closure_mode,
                "is_close_now": closure.closure_mode == OTAInventoryClosure.ClosureMode.CLOSE_NOW,
                "can_reopen": closure.closure_mode == OTAInventoryClosure.ClosureMode.CLOSE_NOW,
                "close_all": closure.close_all,
                "rooms_to_close": closure.rooms_to_close,
                "closed_room_count": (
                    closure.room_type.room_type_count_inventory
                    if closure.close_all else closure.rooms_to_close
                ),
                "note": closure.note,
            })
        booking_rooms = list(BookingRoom.objects.filter(
            room_type__in=room_types,
            booking__source=Booking.Source.OTA,
            booking__inventory_mode=Hotel.InventoryMode.ROOM_TYPE_COUNT,
            booking__status__in=[
                Booking.Status.CONFIRMED,
                Booking.Status.CHECKED_IN,
                Booking.Status.CHECKED_OUT,
            ],
        ).select_related("booking", "room_type").prefetch_related(
            "booking__invoices", "booking__payments",
        ).order_by("booking__created_at", "id"))
        records_by_room_type = defaultdict(list)
        booked_quantities = defaultdict(int)
        for booking_room in booking_rooms:
            booking = booking_room.booking
            is_live = not booking.hotel_ota_inventory_released and booking.status in [
                Booking.Status.PENDING_PAYMENT, Booking.Status.WAITING_PAYMENT,
                Booking.Status.CONFIRMED,
                Booking.Status.CHECKED_IN,
            ]
            if is_live and booking.check_in <= today < booking.check_out:
                record_timeline_status = "active_today"
                color = "blue"
            elif is_live and booking.check_in > today:
                record_timeline_status = "upcoming"
                color = "orange"
            else:
                record_timeline_status = "past"
                color = "grey"
            if timeline_status != "all" and timeline_status != record_timeline_status:
                continue
            booked_quantities[booking_room.room_type_id] += booking_room.quantity
            paid_invoice_ids = {
                payment.invoice_id
                for payment in booking.payments.all()
                if payment.invoice_id and payment.receipt_number
            }
            invoices = [
                {
                    "id": str(invoice.id),
                    "invoice_number": invoice.invoice_number,
                    "status": invoice.status,
                    "total": invoice.total,
                    "currency": invoice.currency,
                    "invoice_pdf_url": _invoice_pdf_url(
                        request, booking, invoice, paid_invoice_ids,
                    ),
                }
                for invoice in booking.invoices.all()
            ]
            records_by_room_type[booking_room.room_type_id].append({
                "assignment_id": None,
                "booking_id": str(booking.id),
                "booking_reference": booking.reference,
                "booking_code": booking.booking_code,
                "booking_status": booking.status,
                **booking.hotel_ota_status_payload,
                "source": booking.source,
                "timeline_status": record_timeline_status,
                "color": color,
                "check_in": str(booking.check_in),
                "check_out": str(booking.check_out),
                "nights": booking.nights,
                "quantity": booking_room.quantity,
                "adults": booking_room.adults,
                "children": booking_room.children,
                "contact_name": booking.contact_name,
                "contact_phone": booking.contact_phone,
                "amount": booking_room.total,
                "currency": booking.currency,
                "invoice_count": len(invoices),
                "invoices": invoices,
                "stay_bill_url": f"/api/v1/admin/bookings/{booking.id}/stay-bill/",
                "invoice_url": booking_invoice_url(booking),
                "receipt_url": booking_receipt_url(booking),
                "physical_room_ids": [],
                "room_numbers": [],
            })
        rows = []
        for room_type in room_types:
            records = records_by_room_type.get(room_type.id, [])
            today_inventory = inventory_today.get(room_type.id)
            count_inventory = room_type.room_type_count_inventory
            # total_rooms is the hotel's PMS/catalog room total. The OTA
            # allotment is independent and must never be auto-selected merely
            # because the hotel subscribed to OTA + PMS.
            catalog_total = physical_totals.get(
                room_type.id,
                count_inventory,
            )
            # This is a record count for the requested timeline, not today's
            # occupancy. By default (timeline_status=all), include quantities
            # from every non-canceled/non-expired OTA booking in this mode.
            booked_rooms = booked_quantities.get(room_type.id, 0)
            # DailyInventory is shared by both inventory modes and its
            # total_rooms value is rewritten when the hotel changes mode.
            # Never use that shared total for a room-type-count response: the
            # dedicated count inventory must remain independent from physical
            # room totals across mode switches.
            closed_rooms = min(
                today_inventory.closed_rooms if today_inventory else 0,
                max(count_inventory - booked_rooms, 0),
            )
            available_rooms = max(
                count_inventory - booked_rooms - closed_rooms,
                0,
            )
            rows.append({
                "room_type_id": room_type.id,
                "core_room_type_id": room_type.core_room_type_id,
                "room_type_name": room_type.name,
                "total_rooms": catalog_total,
                "total_ota_rooms": count_inventory,
                "booked_rooms": booked_rooms,
                "closed_rooms": closed_rooms,
                "available_rooms": available_rooms,
                "assignment_required": False,
                "physical_rooms": [],
                "ota_record_count": len(records),
                "ota_records": records,
                "close_conditions": closures_by_room_type.get(room_type.id, []),
            })
        total_rooms = sum(row["total_rooms"] for row in rows)
        total_ota_rooms = sum(row["total_ota_rooms"] for row in rows)
        today_available_ota_rooms = sum(row["available_rooms"] for row in rows)
        total_booking_count = OTARoomSelectionView._total_booking_count(
            hotel, timeline_status,
        )
        return {
            "direct_booking_package": hotel.package,
            "inventory_mode": "room_type_count",
            "assignment_required": False,
            "total_rooms": total_rooms,
            "total_ota_rooms": total_ota_rooms,
            "today_available_ota_rooms": today_available_ota_rooms,
            "total_booking_count": total_booking_count,
            "applied_timeline_status": timeline_status,
            "room_types": rows,
        }

    @staticmethod
    def _payload(
        hotel, timeline_status="all", physical_room_id=None, request=None,
        include_unselected=False, require_price_setup=False,
    ):
        today = timezone.localdate()
        # Selection must include every active room so the client can both select and
        # deselect OTA inventory. OTA-only feeds apply their own ota_enabled filter.
        rooms_query = PhysicalRoom.objects.filter(hotel=hotel, is_active=True)
        if require_price_setup:
            rooms_query = rooms_query.filter(room_type__room_price_setup=True)
        if physical_room_id is not None:
            rooms_query = rooms_query.filter(id=physical_room_id)
        rooms = list(rooms_query.select_related("room_type").order_by(
            "room_type__name", "building", "floor", "room_number", "id",
        ))
        room_ids = [room.id for room in rooms]
        assignments = list(RoomAssignment.objects.filter(
            physical_room_id__in=room_ids,
            booking_room__booking__source=Booking.Source.OTA,
            booking_room__booking__inventory_mode=Hotel.InventoryMode.PHYSICAL_ROOM,
        ).select_related(
            "booking_room__booking",
        ).prefetch_related(
            "booking_room__booking__invoices",
            "booking_room__booking__payments",
        ))
        records_by_room = defaultdict(list)
        active_booking_counts = defaultdict(int)
        for assignment in assignments:
            booking_room = assignment.booking_room
            booking = booking_room.booking
            is_live_status = booking.status in [
                Booking.Status.PENDING_PAYMENT, Booking.Status.WAITING_PAYMENT,
                Booking.Status.CONFIRMED,
                Booking.Status.CHECKED_IN,
            ]
            if is_live_status and booking.check_in <= today < booking.check_out:
                record_timeline_status = "active_today"
                color = "blue"
                sort_key = (0, booking.check_in, booking.check_out, str(booking.id))
            elif is_live_status and booking.check_in > today:
                record_timeline_status = "upcoming"
                color = "orange"
                sort_key = (1, booking.check_in, booking.check_out, str(booking.id))
            else:
                record_timeline_status = "past"
                color = "grey"
                # Closest past record first.
                sort_key = (2, -booking.check_out.toordinal(), -booking.check_in.toordinal(), str(booking.id))
            if record_timeline_status in ["active_today", "upcoming"] and assignment.released_at is None:
                active_booking_counts[assignment.physical_room_id] += 1
            paid_invoice_ids = {
                payment.invoice_id
                for payment in booking.payments.all()
                if payment.invoice_id and payment.receipt_number
            }
            invoices = [
                {
                    "id": str(invoice.id),
                    "invoice_number": invoice.invoice_number,
                    "status": invoice.status,
                    "total": invoice.total,
                    "currency": invoice.currency,
                    "invoice_pdf_url": _invoice_pdf_url(
                        request, booking, invoice, paid_invoice_ids,
                    ),
                }
                for invoice in booking.invoices.all()
            ]
            records_by_room[assignment.physical_room_id].append((sort_key, {
                "assignment_id": assignment.id,
                "booking_id": str(booking.id),
                "booking_reference": booking.reference,
                "booking_status": booking.status,
                **booking.hotel_ota_status_payload,
                "source": booking.source,
                "timeline_status": record_timeline_status,
                "color": color,
                "check_in": str(booking.check_in),
                "check_out": str(booking.check_out),
                "nights": booking.nights,
                "adults": booking_room.adults,
                "children": booking_room.children,
                "contact_name": booking.contact_name,
                "contact_phone": booking.contact_phone,
                "amount": booking_room.total,
                "currency": booking.currency,
                "invoice_count": len(invoices),
                "invoices": invoices,
                "stay_bill_url": f"/api/v1/admin/bookings/{booking.id}/stay-bill/",
                "invoice_url": booking_invoice_url(booking),
                "receipt_url": booking_receipt_url(booking),
            }))
        for room_id, records in records_by_room.items():
            records_by_room[room_id] = [payload for _key, payload in sorted(records, key=lambda item: item[0])]

        active_booking_counts_from_query = dict(RoomAssignment.objects.filter(
            physical_room__hotel=hotel,
            physical_room__is_active=True,
            released_at__isnull=True,
            booking_room__booking__source=Booking.Source.OTA,
            booking_room__booking__inventory_mode=Hotel.InventoryMode.PHYSICAL_ROOM,
            booking_room__booking__status__in=[Booking.Status.PENDING_PAYMENT, Booking.Status.WAITING_PAYMENT, Booking.Status.CONFIRMED],
            booking_room__booking__check_out__gt=timezone.localdate(),
        ).values("physical_room_id").annotate(total=Count("id")).values_list("physical_room_id", "total"))
        grouped = {}
        for room in rooms:
            group = grouped.setdefault(room.room_type_id, {
                "room_type_id": room.room_type_id,
                "core_room_type_id": room.room_type.core_room_type_id,
                "room_type_name": room.room_type.name,
                "total_rooms": 0,
                "selected_count": 0,
                "rooms": [],
            })
            group["total_rooms"] += 1
            group["selected_count"] += int(room.ota_enabled)
            group.setdefault("open_count", 0)
            group["open_count"] += int(room.ota_enabled and room.ota_sale_open)
            if not include_unselected and not room.ota_enabled:
                continue
            all_ota_records = records_by_room.get(room.id, [])
            record_summary = {
                "all": len(all_ota_records),
                "active_today": sum(item["timeline_status"] == "active_today" for item in all_ota_records),
                "upcoming": sum(item["timeline_status"] == "upcoming" for item in all_ota_records),
                "past": sum(item["timeline_status"] == "past" for item in all_ota_records),
            }
            ota_records = (
                all_ota_records
                if timeline_status == "all"
                else [item for item in all_ota_records if item["timeline_status"] == timeline_status]
            )
            group["rooms"].append({
                "physical_room_id": room.id,
                "core_physical_room_id": room.core_physical_room_id,
                "room_number": room.room_number,
                "building_id": room.core_building_id,
                "building": room.building,
                "floor_id": room.core_floor_id,
                "floor": room.floor,
                **OTARoomSelectionView._room_card_details(room),
                "is_ota_selected": room.ota_enabled,
                "ota_sale_open": room.ota_sale_open,
                "ota_sale_status": (
                    "not_selected" if not room.ota_enabled
                    else "open" if room.ota_sale_open
                    else "closed"
                ),
                "active_ota_bookings": active_booking_counts_from_query.get(room.id, active_booking_counts.get(room.id, 0)),
                "ota_record_count": len(ota_records),
                "ota_record_total": len(all_ota_records),
                "ota_record_summary": record_summary,
                "applied_timeline_status": timeline_status,
                "ota_records": ota_records,
                "history_url": f"/api/v1/admin/physical-rooms/{room.core_physical_room_id or room.id}/history/",
                "ota_history_url": f"/api/v1/admin/ota-rooms/{room.id}/history/",
                "sale_status_url": f"/api/v1/admin/ota-rooms/{room.id}/sale-status/",
            })
        return {
            "direct_booking_package": hotel.package,
            "inventory_mode": Hotel.InventoryMode.PHYSICAL_ROOM,
            "total_rooms": len(rooms),
            "total_ota_rooms": sum(int(room.ota_enabled) for room in rooms),
            "total_open_ota_rooms": sum(int(room.ota_enabled and room.ota_sale_open) for room in rooms),
            "total_booking_count": OTARoomSelectionView._total_booking_count(
                hotel, timeline_status,
            ),
            "selected_room_ids": [room.id for room in rooms if room.ota_enabled],
            "deselected_room_ids": [room.id for room in rooms if not room.ota_enabled],
            "applied_timeline_status": timeline_status,
            "include_unselected": include_unselected,
            # Keep the room-type card visible even when none of its physical
            # rooms has been selected for OTA yet. include_unselected controls
            # the nested room rows, not whether the room type itself exists.
            "room_types": list(grouped.values()),
        }

    @staticmethod
    def _selection_payload(*args, **kwargs):
        payload = OTARoomSelectionView._payload(*args, **kwargs)
        removed = {'room_view', 'room_views', 'room_standard', 'room_standard_id',
                   'bed_type', 'bed_types', 'beds'}
        for room_type in payload.get('room_types', []):
            for room in room_type.get('rooms', []):
                for key in removed:
                    room.pop(key, None)
        return payload

    @staticmethod
    def _selection_room_type(request, hotel):
        if 'room_type_id' not in request.query_params:
            return None
        room_type_id = serializers.IntegerField(min_value=1).run_validation(request.query_params['room_type_id'])
        return get_object_or_404(RoomType, pk=room_type_id, hotel=hotel)

    @staticmethod
    def _selection_rows(request, hotel, room_type):
        rooms = PhysicalRoom.objects.filter(hotel=hotel, room_type=room_type, is_active=True).order_by(
            'building', 'floor', 'room_number', 'id')
        if 'is_selected' in request.query_params:
            selected = serializers.BooleanField().run_validation(request.query_params['is_selected'])
            rooms = rooms.filter(ota_enabled=selected)
        rows = [{'id':room.pk,'core_physical_room_id':room.core_physical_room_id,
            'room_type_id':room.room_type_id,'room_type_name':room_type.name,
            'room_number':room.room_number,'building_id':room.core_building_id,'building':room.building,
            'floor_id':room.core_floor_id,'floor':room.floor,'status':room.status,
            'is_selected':room.ota_enabled,'ota_enabled':room.ota_enabled,'ota_sale_open':room.ota_sale_open,
            'can_add_to_ota':not room.ota_enabled} for room in rooms]

        from booking.ota_room_closures import closure_statuses
        states = closure_statuses(rooms, hotel)
        for row in rows:
            row.update(states[row['id']])
        close = serializers.BooleanField().run_validation(request.query_params.get('close',False))
        reopen = serializers.BooleanField().run_validation(request.query_params.get('reopen',False))
        if close and reopen:
            raise ValidationError('Use close=true or reopen=true, not both.')
        if close:
            rows = [row for row in rows if row['is_selected'] and not row['has_close_condition']]
        if reopen:
            rows = [row for row in rows if row['is_selected'] and row['has_close_condition']]
        return rows

    def get(self, request):
        query = OTARoomTimelineQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        hotel = self._hotel(request)
        room_type = self._selection_room_type(request, hotel)
        if room_type is not None:
            if hotel.inventory_mode != Hotel.InventoryMode.PHYSICAL_ROOM:
                raise ValidationError('Physical-room selection requires physical_room inventory mode.')
            return success(self._selection_rows(request, hotel, room_type))
        if hotel.inventory_mode == Hotel.InventoryMode.ROOM_TYPE_COUNT:
            return success(self._ota_only_payload(
                hotel,
                timeline_status=query.validated_data["timeline_status"],
                request=request,
            ))
        return success(self._selection_payload(
            hotel,
            timeline_status=query.validated_data["timeline_status"],
            request=request,
            include_unselected=query.validated_data["include_unselected"],
            require_price_setup=True,
        ))

    @transaction.atomic
    def patch(self, request):
        hotel = self._hotel(request)
        serializer = OTAInventoryModeUpdateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        inventory_mode = serializer.validated_data["inventory_mode"]
        if hotel.inventory_mode != inventory_mode:
            previous_inventory_mode = hotel.inventory_mode
            hotel.inventory_mode = inventory_mode
            hotel.save(update_fields=["inventory_mode"])
            room_types = hotel.room_types.filter(
                core_active=True,
                booking_enabled=True,
            )
            if (
                previous_inventory_mode == Hotel.InventoryMode.PHYSICAL_ROOM
                and inventory_mode == Hotel.InventoryMode.ROOM_TYPE_COUNT
            ):
                # Physical inventory used to be copied into
                # room_type_count_inventory during initial migration. For a
                # hotel that has never configured count mode, switching modes
                # must start from zero rather than inherit physical-room totals.
                room_types.filter(
                    room_type_count_configured=False,
                ).update(room_type_count_inventory=0)
            if inventory_mode == Hotel.InventoryMode.PHYSICAL_ROOM:
                DailyInventory.objects.filter(
                    room_type__in=room_types,
                    stay_date__gte=timezone.localdate(),
                ).update(closed_rooms=0)
            for room_type in room_types:
                inventory_result = ensure_daily_inventory_for_room_type(room_type)
                reconcile_daily_inventory_for_room_type(
                    room_type,
                    inventory_result["start_date"],
                    inventory_result["end_date"] + timedelta(days=1),
                )
        if inventory_mode == Hotel.InventoryMode.ROOM_TYPE_COUNT:
            return success(self._ota_only_payload(hotel, request=request))
        return success(self._selection_payload(hotel, request=request, require_price_setup=True))

    @transaction.atomic
    def put(self, request):
        hotel = self._hotel(request)
        Hotel.objects.select_for_update().get(pk=hotel.pk)
        selected_room_type = self._selection_room_type(request, hotel)
        if selected_room_type is not None and hotel.inventory_mode != Hotel.InventoryMode.PHYSICAL_ROOM:
            raise ValidationError('Physical-room selection requires physical_room inventory mode.')
        if hotel.inventory_mode == Hotel.InventoryMode.ROOM_TYPE_COUNT:
            serializer = OTAInventoryUpdateSerializer(data=request.data)
            serializer.is_valid(raise_exception=True)
            requested = serializer.validated_data["room_types"]
            room_type_ids = [item["room_type_id"] for item in requested]
            room_types = list(RoomType.objects.select_for_update().filter(
                hotel=hotel,
                id__in=room_type_ids,
                core_active=True,
            ))
            if len(room_types) != len(room_type_ids):
                found_ids = {room_type.id for room_type in room_types}
                raise ValidationError({
                    "room_type_ids": (
                        "Room types are inactive, missing, or belong to another business: "
                        f"{sorted(set(room_type_ids) - found_ids)}."
                    ),
                })
            room_types_by_id = {room_type.id: room_type for room_type in room_types}
            conflicts = []
            for item in requested:
                room_type = room_types_by_id[item["room_type_id"]]
                for inventory in DailyInventory.objects.select_for_update().filter(
                    room_type=room_type,
                    stay_date__gte=timezone.localdate(),
                ):
                    committed = inventory.held_rooms + inventory.reserved_rooms
                    if committed > item["total_rooms"]:
                        conflicts.append({
                            "room_type_id": room_type.id,
                            "room_type_name": room_type.name,
                            "date": str(inventory.stay_date),
                            "requested_total_rooms": item["total_rooms"],
                            "committed_rooms": committed,
                        })
            if conflicts:
                raise ValidationError({
                    "inventory": "OTA inventory cannot be lower than existing booking commitments.",
                    "conflict_dates": conflicts,
                })
            for item in requested:
                room_type = room_types_by_id[item["room_type_id"]]
                room_type.room_type_count_inventory = item["total_rooms"]
                room_type.room_type_count_configured = True
                room_type.save(update_fields=[
                    "room_type_count_inventory",
                    "room_type_count_configured",
                ])
                ensure_daily_inventory_for_room_type(
                    room_type,
                    total_rooms=item["total_rooms"],
                )
            return success(self._ota_only_payload(hotel, request=request))
        serializer = OTARoomSelectionUpdateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        selected_ids = serializer.validated_data["selected_room_ids"]
        deselected_ids = serializer.validated_data["deselected_room_ids"]
        requested_ids = set(selected_ids + deselected_ids)
        rooms = list(PhysicalRoom.objects.select_for_update().filter(
            hotel=hotel, is_active=True, id__in=requested_ids,
        ).select_related("room_type"))
        if len(rooms) != len(requested_ids):
            found_ids = {room.id for room in rooms}
            raise ValidationError({
                "room_ids": f"Rooms are inactive, missing, or belong to another business: {sorted(requested_ids - found_ids)}."
            })

        if selected_room_type is not None and any(room.room_type_id != selected_room_type.pk for room in rooms):
            raise ValidationError({'room_ids':'All room IDs must belong to the selected room type.'})
        affected_room_types = {room.room_type_id: room.room_type for room in rooms}
        selected_set = set(selected_ids)
        deselected_set = set(deselected_ids)
        conflicts = []
        today = timezone.localtime(timezone.now(), ZoneInfo(hotel.timezone)).date()
        from booking.ota_selection_commitments import ota_commitments_by_date
        for room_type_id, room_type in affected_room_types.items():
            final_selected_ids = set(PhysicalRoom.objects.filter(
                room_type_id=room_type_id, is_active=True, ota_enabled=True, ota_sale_open=True,
            ).values_list("id", flat=True))
            previous_selected_ids = set(final_selected_ids)
            final_selected_ids.update(
                room.id for room in rooms
                if room.room_type_id == room_type_id
                and room.id in selected_set
                and (room.ota_sale_open or not room.ota_enabled)
            )
            final_selected_ids.difference_update(room.id for room in rooms if room.room_type_id == room_type_id and room.id in deselected_set)
            # Adding rooms never reduces the existing OTA pool capacity.
            if previous_selected_ids.issubset(final_selected_ids):
                continue
            # Retain shared inventory locking while deriving commitments from
            # OTA bookings rather than the combined OTA/PMS cached counters.
            list(DailyInventory.objects.select_for_update().filter(
                room_type_id=room_type_id, stay_date__gte=today,
            ).values_list('pk', flat=True))
            # DailyInventory is shared with PMS in physical mode. Only actual
            # live OTA commitments restrict OTA pool enrollment changes.
            for stay_date, committed in sorted(ota_commitments_by_date(room_type, today).items()):
                blocked = PhysicalRoomBlock.objects.filter(
                    physical_room_id__in=final_selected_ids,
                    is_active=True,
                    start_date__lte=stay_date,
                    end_date__gte=stay_date,
                ).values("physical_room_id").distinct().count()
                capacity = max(len(final_selected_ids) - blocked, 0)
                if committed > capacity:
                    conflicts.append({
                        "room_type_id": room_type_id,
                        "room_type_name": room_type.name,
                        "date": str(stay_date),
                        "ota_capacity_after_change": capacity,
                        "committed_rooms": committed,
                    })
        if conflicts:
            raise ValidationError({
                "selection": "OTA room capacity would be lower than existing booking commitments.",
                "conflict_dates": conflicts,
            })

        previous_states = {room.id: room.ota_enabled for room in rooms}
        newly_selected_ids = [room.id for room in rooms if room.id in selected_set and not room.ota_enabled]
        PhysicalRoom.objects.filter(id__in=selected_set).update(ota_enabled=True)
        from booking.models import OTAPhysicalRoomClosure
        pending_closures = OTAPhysicalRoomClosure.objects.filter(is_active=True).filter(
            Q(end_at__isnull=True) | Q(end_at__gt=timezone.now())).values_list('physical_room_id',flat=True)
        PhysicalRoom.objects.filter(id__in=newly_selected_ids).exclude(pk__in=pending_closures).update(ota_sale_open=True)
        PhysicalRoom.objects.filter(id__in=deselected_set).update(ota_enabled=False)
        actor_id = _core_user_id(request)
        PhysicalRoomActionHistory.objects.bulk_create([
            PhysicalRoomActionHistory(
                physical_room=room,
                action=PhysicalRoomActionHistory.Action.STATUS_CHANGED,
                actor_type=PhysicalRoomActionHistory.ActorType.HOTEL_ADMIN,
                actor_core_user_id=actor_id,
                note="Added to OTA room pool" if room.id in selected_set else "Removed from OTA room pool",
                metadata={
                    "ota_selection_changed": True,
                    "previous_ota_enabled": previous_states[room.id],
                    "ota_enabled": room.id in selected_set,
                },
            )
            for room in rooms
            if previous_states[room.id] != (room.id in selected_set)
        ])
        for room_type in affected_room_types.values():
            ensure_daily_inventory_for_room_type(room_type)
        if selected_room_type is not None:
            return success(self._selection_rows(request, hotel, selected_room_type))
        return success(self._selection_payload(hotel, request=request, require_price_setup=True))


class OTARoomHistoryView(APIView):
    permission_classes = [HasBookingAdminKey]
    business_scoped = True

    def get(self, request, physical_room_id):
        hotel = OTARoomSelectionView._hotel(request)
        query = OTARoomTimelineQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        timeline_status = query.validated_data["timeline_status"]
        # Build the complete room timeline first, then hide incomplete and
        # terminally canceled/expired bookings from this history endpoint.
        # Other OTA room-selection views keep their existing behavior.
        payload = OTARoomSelectionView._payload(
            hotel,
            timeline_status="all",
            physical_room_id=physical_room_id,
            request=request,
            include_unselected=True,
        )
        room_payload = next((
            room
            for room_type in payload["room_types"]
            for room in room_type["rooms"]
        ), None)
        if not room_payload:
            raise NotFound("Physical room is not available for this business.")

        visible_records = [
            record
            for record in room_payload["ota_records"]
            if record["booking_status"] in {
                Booking.Status.CONFIRMED,
                Booking.Status.CHECKED_IN,
                Booking.Status.CHECKED_OUT,
            }
        ]
        filtered_records = (
            visible_records
            if timeline_status == "all"
            else [
                record for record in visible_records
                if record["timeline_status"] == timeline_status
            ]
        )
        visible_summary = {
            "all": len(visible_records),
            "active_today": sum(
                record["timeline_status"] == "active_today"
                for record in visible_records
            ),
            "upcoming": sum(
                record["timeline_status"] == "upcoming"
                for record in visible_records
            ),
            "past": sum(
                record["timeline_status"] == "past"
                for record in visible_records
            ),
        }

        return success({
            "physical_room": {
                key: value
                for key, value in room_payload.items()
                if key not in {
                    "ota_records",
                    "ota_record_count",
                    "ota_record_total",
                    "ota_record_summary",
                    "applied_timeline_status",
                }
            },
            "applied_timeline_status": timeline_status,
            "ota_record_count": len(filtered_records),
            "ota_record_total": len(visible_records),
            "ota_record_summary": visible_summary,
            "ota_records": filtered_records,
        })


class OTARecordListView(APIView):
    """Flat OTA booking feed for both physical-room and room-count inventory."""

    permission_classes = [HasBookingAdminKey]
    business_scoped = True

    @staticmethod
    def _room_type_card_details(room_type):
        snapshot = room_type.core_snapshot or {}
        beds = snapshot.get("beds") or []
        bed_types = [
            bed.get("bed_type")
            for bed in beds
            if isinstance(bed, dict) and bed.get("bed_type")
        ]
        room_views = snapshot_room_views(snapshot)
        room_view = (
            snapshot.get("room_view")
            or snapshot.get("view")
            or (room_views[0] if room_views else None)
        )
        if not room_views and room_view:
            room_views = [room_view]
        room_area = snapshot.get("room_area")
        if room_area is None:
            room_area = snapshot.get("size_sqft")
        area_unit = snapshot.get("area_unit")
        room_standard = snapshot.get("room_standard")
        return {
            "room_type": {
                "id": room_type.id,
                "core_room_type_id": room_type.core_room_type_id,
                "name": room_type.name,
            },
            "room_type_name": room_type.name,
            "room_standard": room_standard,
            "room_standard_id": (
                room_standard.get("id") if isinstance(room_standard, dict) else None
            ),
            "beds": beds,
            "bed_type": snapshot_bed_type(snapshot),
            "bed_types": bed_types,
            "room_view": room_view,
            "room_views": room_views,
            "room_area": room_area,
            "area_unit": area_unit,
            "size_sqft": snapshot.get("size_sqft") or (
                room_area if area_unit == "sqft" else None
            ),
            "room_area_text": (
                f"{room_area} {area_unit}"
                if room_area is not None and area_unit
                else None
            ),
        }

    @staticmethod
    def _booking_room_records(request, hotel, limit=None, offset=1):
        booking_rooms = BookingRoom.objects.filter(
            room_type__hotel=hotel,
            booking__source=Booking.Source.OTA,
            booking__status__in=[
                Booking.Status.CONFIRMED,
                Booking.Status.CHECKED_IN,
                Booking.Status.CHECKED_OUT,
            ],
        )
        search = str(request.query_params.get("search") or "").strip()
        if search:
            booking_rooms = booking_rooms.filter(
                Q(booking__booking_code__icontains=search)
                | Q(booking__reference__icontains=search)
                | Q(room_type__name__icontains=search)
                | Q(booking__contact_name__icontains=search)
                | Q(booking__contact_phone__icontains=search)
                | Q(booking__contact_email__icontains=search)
                | Q(booking__guests__name__icontains=search)
                | Q(booking__guests__phone__icontains=search)
                | Q(booking__guests__email__icontains=search)
            ).distinct()
        booking_rooms = booking_rooms.select_related(
            "room_type",
            "booking",
        ).prefetch_related(
            "assignments__physical_room",
            "booking__guests__identity_documents",
            "booking__invoices",
            "booking__payments",
        ).order_by(
            "-booking__check_in",
            "-id",
        )

        total_count = booking_rooms.count()
        if limit is not None:
            start = (offset - 1) * limit
            booking_rooms = booking_rooms[start:start + limit]

        try:
            zone = ZoneInfo(hotel.timezone or "Asia/Yangon")
        except (ZoneInfoNotFoundError, ValueError):
            zone = ZoneInfo("Asia/Yangon")
        today = timezone.localdate(timezone=zone)
        records = []
        for booking_room in booking_rooms:
            booking = booking_room.booking
            assignments = (
                sorted(
                    booking_room.assignments.all(),
                    key=lambda assignment: (
                        assignment.released_at is not None,
                        assignment.id,
                    ),
                )
                if hotel.inventory_mode == Hotel.InventoryMode.PHYSICAL_ROOM
                else []
            )
            active_assignments = [
                assignment for assignment in assignments
                if assignment.released_at is None
            ]
            primary_assignment = active_assignments[0] if active_assignments else (
                assignments[0] if assignments else None
            )
            primary_room = (
                primary_assignment.physical_room if primary_assignment else None
            )
            assignment_payload = [
                {
                    "assignment_id": assignment.id,
                    "assigned_at": assignment.assigned_at,
                    "released_at": assignment.released_at,
                    "physical_room_id": assignment.physical_room_id,
                    "core_physical_room_id": assignment.physical_room.core_physical_room_id,
                    "room_number": assignment.physical_room.room_number,
                    "building_id": assignment.physical_room.core_building_id,
                    "building": assignment.physical_room.building,
                    "floor_id": assignment.physical_room.core_floor_id,
                    "floor": assignment.physical_room.floor,
                }
                for assignment in assignments
            ]
            guests = sorted(booking.guests.all(), key=lambda guest: guest.id)
            primary_guest = next((guest for guest in guests if guest.is_primary), None)
            paid_invoice_ids = {
                payment.invoice_id
                for payment in booking.payments.all()
                if payment.invoice_id and payment.receipt_number
            }
            invoices = [
                {
                    "id": str(invoice.id),
                    "invoice_number": invoice.invoice_number,
                    "status": invoice.status,
                    "total": invoice.total,
                    "currency": invoice.currency,
                    "invoice_pdf_url": _invoice_pdf_url(
                        request, booking, invoice, paid_invoice_ids,
                    ),
                }
                for invoice in booking.invoices.all()
            ]
            divisor = booking.nights * booking_room.quantity
            date_status = (
                "upcoming" if today < booking.check_in
                else "past" if today >= booking.check_out
                else "active"
            )
            created_local = timezone.localtime(booking.created_at, timezone=zone)
            created_days_ago = max((today - created_local.date()).days, 0)
            created_label = (
                "Today" if created_days_ago == 0
                else "Yesterday" if created_days_ago == 1
                else f"{created_days_ago} days ago"
            )
            records.append({
                "booking_room_id": booking_room.id,
                "assignment_id": primary_assignment.id if primary_assignment else None,
                "assigned_at": primary_assignment.assigned_at if primary_assignment else None,
                "released_at": primary_assignment.released_at if primary_assignment else None,
                "created_at": booking.created_at,
                "created_date": created_local.date(),
                "created_time": created_local.strftime("%H:%M"),
                "created_days_ago": created_days_ago,
                "created_at_label": created_label,
                "physical_room_id": primary_room.id if primary_room else None,
                "core_physical_room_id": primary_room.core_physical_room_id if primary_room else None,
                "room_number": primary_room.room_number if primary_room else None,
                "building_id": primary_room.core_building_id if primary_room else None,
                "building": primary_room.building if primary_room else None,
                "floor_id": primary_room.core_floor_id if primary_room else None,
                "floor": primary_room.floor if primary_room else None,
                **(
                    OTARoomSelectionView._room_card_details(primary_room)
                    if primary_room
                    else OTARecordListView._room_type_card_details(booking_room.room_type)
                ),
                "assignments": assignment_payload,
                "unassigned_quantity": (
                    max(booking_room.quantity - len(active_assignments), 0)
                    if hotel.inventory_mode == Hotel.InventoryMode.PHYSICAL_ROOM
                    else 0
                ),
                "booking_id": str(booking.id),
                "booking_code": booking.booking_code,
                "booking_reference": booking.reference,
                "booking_status": booking.status,
                **booking.hotel_ota_status_payload,
                "check_in_date_status": date_status,
                "source": booking.source,
                "check_in": booking.check_in,
                "check_out": booking.check_out,
                "nights": booking.nights,
                "quantity": booking_room.quantity,
                "adults": booking_room.adults,
                "children": booking_room.children,
                "contact_name": booking.contact_name,
                "contact_phone": booking.contact_phone,
                "guest": {
                    "id": primary_guest.id if primary_guest else None,
                    "name": primary_guest.name if primary_guest else booking.contact_name,
                    "phone": primary_guest.phone if primary_guest else booking.contact_phone,
                },
                "guests": GuestSerializer(guests, many=True).data,
                "amount": booking_room.total,
                "price_per_night": (
                    booking_room.total / divisor if divisor > 0 else booking_room.total
                ),
                "currency": booking.currency,
                "invoice_count": len(invoices),
                "invoices": invoices,
                "stay_bill_url": f"/api/v1/admin/bookings/{booking.id}/stay-bill/",
                "invoice_url": booking_invoice_url(booking),
                "receipt_url": booking_receipt_url(booking),
            })
        return records, total_count

    def get(self, request):
        hotel = OTARoomSelectionView._hotel(request)
        raw_limit = request.query_params.get("limit")
        raw_offset = request.query_params.get("offset")
        paginate = raw_limit not in (None, "") or raw_offset not in (None, "")
        limit = _positive_query_int(request, "limit", 20) if raw_limit not in (None, "") else (20 if paginate else None)
        offset = _positive_query_int(request, "offset", 1) if raw_offset not in (None, "") else 1
        records, total_count = self._booking_room_records(request, hotel, limit=limit, offset=offset)
        total_pages = ((total_count + limit - 1) // limit if limit else int(total_count > 0))
        return success({
            "inventory_mode": hotel.inventory_mode,
            "timezone": hotel.timezone or "Asia/Yangon",
            "ordering": "-check_in",
            "count": total_count,
            "returned_count": len(records),
            "limit": limit,
            "offset": offset if paginate else None,
            "total_pages": total_pages,
            "has_next": bool(paginate and offset < total_pages),
            "has_previous": bool(paginate and offset > 1),
            "rooms": records,
        })


class OTAGuestRecordListView(APIView):
    """One row per guest and OTA booking, with rooms grouped under that row."""
    permission_classes = [HasBookingAdminKey]
    business_scoped = True

    def get(self, request):
        hotel = OTARoomSelectionView._hotel(request)
        search = str(request.query_params.get("search") or "").strip()
        raw_limit = request.query_params.get("limit")
        raw_offset = request.query_params.get("offset")
        paginate = raw_limit not in (None, "") or raw_offset not in (None, "")
        limit = _positive_query_int(request, "limit", 20) if paginate else None
        offset = _positive_query_int(request, "offset", 1) if paginate else 1
        bookings = Booking.objects.filter(hotel=hotel, source=Booking.Source.OTA,
            status__in=[Booking.Status.CONFIRMED, Booking.Status.CHECKED_IN, Booking.Status.CHECKED_OUT])
        if search:
            bookings = bookings.filter(Q(booking_code__icontains=search) | Q(reference__icontains=search)
                | Q(contact_name__icontains=search) | Q(contact_phone__icontains=search)
                | Q(contact_email__icontains=search) | Q(guests__name__icontains=search)
                | Q(guests__phone__icontains=search) | Q(guests__email__icontains=search)).distinct()
        bookings = bookings.prefetch_related("guests", "rooms__room_type").order_by("-check_in", "-created_at", "-id")
        from booking.remittance_services import hotel_timezone
        zone = hotel_timezone(hotel)
        today = timezone.localdate(timezone=zone)
        results = []
        for booking in bookings:
            rooms = list(booking.rooms.all())
            guests = [{"id": guest.id, "name": guest.name, "phone": guest.phone,
                       "email": guest.email, "is_primary": guest.is_primary}
                      for guest in sorted(booking.guests.all(), key=lambda guest: guest.id)]
            if not guests:
                guests = [{"id": None, "name": booking.contact_name, "phone": booking.contact_phone,
                           "email": booking.contact_email, "is_primary": True}]
            created = timezone.localtime(booking.created_at, timezone=zone)
            days_ago = max((today - created.date()).days, 0)
            for guest in guests:
                if search and not any(search.casefold() in str(value or "").casefold() for value in
                    (booking.booking_code, booking.reference, guest["name"], guest["phone"], guest["email"])):
                    continue
                results.append({
                    "guest_id": guest["id"], "guest": guest,
                    "booking_id": str(booking.id), "booking_code": booking.booking_code,
                    "booking_reference": booking.reference, "booking_status": booking.status,
                    **booking.hotel_ota_status_payload,
                    "check_in": booking.check_in, "check_out": booking.check_out,
                    "check_in_date_status": ("upcoming" if today < booking.check_in
                                             else "past" if today >= booking.check_out else "active"),
                    "nights": booking.nights,
                    "guest_count": sum(room.adults + room.children for room in rooms),
                    "room_type_name": ", ".join(dict.fromkeys(room.room_type.name for room in rooms)),
                    "rooms": [{"booking_room_id": room.id, "room_type_id": room.room_type_id,
                               "core_room_type_id": room.room_type.core_room_type_id,
                               "room_type_name": room.room_type.name, "quantity": room.quantity,
                               "adults": room.adults, "children": room.children} for room in rooms],
                    "created_at": booking.created_at, "created_date": created.date(),
                    "created_time": created.strftime("%H:%M"), "created_days_ago": days_ago,
                    "created_at_label": "Today" if days_ago == 0 else "Yesterday" if days_ago == 1 else f"{days_ago} days ago",
                })
        count = len(results)
        if paginate:
            results = results[(offset - 1) * limit:offset * limit]
        total_pages = (count + limit - 1) // limit if limit else int(count > 0)
        return success({"inventory_mode": hotel.inventory_mode, "timezone": str(zone),
            "ordering": "-check_in", "count": count, "returned_count": len(results),
            "limit": limit, "offset": offset if paginate else None, "total_pages": total_pages,
            "has_next": bool(paginate and offset < total_pages),
            "has_previous": bool(paginate and offset > 1), "guests": results})


class OTARoomSaleStatusView(APIView):
    permission_classes = [HasBookingAdminKey]
    business_scoped = True

    @transaction.atomic
    def post(self, request, physical_room_id):
        hotel = OTARoomSelectionView._hotel(request)
        if hotel.inventory_mode == Hotel.InventoryMode.PHYSICAL_ROOM:
            Hotel.objects.select_for_update().get(pk=hotel.pk)
        serializer = OTARoomSaleStatusSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        room = PhysicalRoom.objects.select_for_update().select_related("room_type").filter(
            id=physical_room_id,
            hotel=hotel,
            is_active=True,
        ).first()
        if not room:
            raise NotFound("Physical room is not available for this business.")
        if not room.ota_enabled:
            raise ValidationError({"physical_room_id": "Select this room for OTA before opening or closing OTA sales."})

        action = serializer.validated_data["action"]
        should_open = action == "open"
        conditions = None
        if hotel.inventory_mode == Hotel.InventoryMode.PHYSICAL_ROOM:
            from booking.models import OTAPhysicalRoomClosure
            now = timezone.now()
            conditions = OTAPhysicalRoomClosure.objects.filter(physical_room=room,is_active=True)
            conditions.filter(end_at__lte=now).update(is_active=False)
            if should_open:
                cancelled = conditions.update(is_active=False)
                if cancelled:
                    ensure_daily_inventory_for_room_type(room.room_type)
            elif conditions.filter(end_at__isnull=False).exists():
                raise ValidationError('A room can have only one close condition. Reopen it first.')
        if room.ota_sale_open == should_open:
            return success(OTARoomSelectionView._payload(
                hotel, request=request,
            ))

        if not should_open:
            today = timezone.localdate()
            conflicts = RoomAssignment.objects.filter(
                physical_room=room,
                released_at__isnull=True,
                booking_room__booking__source=Booking.Source.OTA,
                booking_room__booking__inventory_mode=Hotel.InventoryMode.PHYSICAL_ROOM,
                booking_room__booking__status__in=[
                    Booking.Status.PENDING_PAYMENT, Booking.Status.WAITING_PAYMENT,
                    Booking.Status.CONFIRMED,
                    Booking.Status.CHECKED_IN,
                ],
                booking_room__booking__check_out__gt=today,
            ).select_related("booking_room__booking").order_by(
                "booking_room__booking__check_in", "booking_room__booking__check_out",
            )
            conflict_bookings = [
                {
                    "booking_id": str(item.booking_room.booking.id),
                    "booking_reference": item.booking_room.booking.reference,
                    "status": item.booking_room.booking.status,
                    "check_in": str(item.booking_room.booking.check_in),
                    "check_out": str(item.booking_room.booking.check_out),
                    "contact_name": item.booking_room.booking.contact_name,
                }
                for item in conflicts
            ]
            if conflict_bookings:
                raise ValidationError({
                    "ota_sale_status": "Room cannot be closed while it has active or upcoming OTA bookings.",
                    "conflict_bookings": conflict_bookings,
                })

            inventory_conflicts = []
            open_room_ids = set(PhysicalRoom.objects.filter(
                room_type=room.room_type,
                is_active=True,
                ota_enabled=True,
                ota_sale_open=True,
            ).exclude(id=room.id).values_list("id", flat=True))
            for inventory in DailyInventory.objects.select_for_update().filter(
                room_type=room.room_type,
                stay_date__gte=today,
            ).order_by("stay_date"):
                blocked = PhysicalRoomBlock.objects.filter(
                    physical_room_id__in=open_room_ids,
                    is_active=True,
                    start_date__lte=inventory.stay_date,
                    end_date__gte=inventory.stay_date,
                ).values("physical_room_id").distinct().count()
                capacity = max(len(open_room_ids) - blocked, 0)
                committed = inventory.held_rooms + inventory.reserved_rooms
                if committed > capacity:
                    inventory_conflicts.append({
                        "date": str(inventory.stay_date),
                        "ota_capacity_after_close": capacity,
                        "committed_rooms": committed,
                    })
            if inventory_conflicts:
                raise ValidationError({
                    "ota_sale_status": "Closing this room would reduce OTA capacity below existing commitments.",
                    "conflict_dates": inventory_conflicts,
                })

        previous = room.ota_sale_open
        room.ota_sale_open = should_open
        room.save(update_fields=["ota_sale_open"])
        if conditions is not None and not should_open and not conditions.exists():
            OTAPhysicalRoomClosure.objects.create(physical_room=room,start_at=now,note=serializer.validated_data.get('note',''))
        _record_room_history(
            room,
            (
                PhysicalRoomActionHistory.Action.OTA_SALE_OPENED
                if should_open else PhysicalRoomActionHistory.Action.OTA_SALE_CLOSED
            ),
            request=request,
            note=serializer.validated_data.get("note", ""),
            metadata={
                "previous_ota_sale_open": previous,
                "ota_sale_open": should_open,
            },
        )
        ensure_daily_inventory_for_room_type(room.room_type)
        return success(OTARoomSelectionView._payload(
            hotel, request=request,
        ))


class RoomBoardView(APIView):
    permission_classes = [HasBookingAdminKey]
    business_scoped = True

    def get(self, request):
        serializer = RoomBoardQuerySerializer(data=request.query_params)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        scoped_business_id = getattr(request, "booking_core_business_id", None)
        requested_business_id = data.get("core_business_id")
        if scoped_business_id and requested_business_id and scoped_business_id != requested_business_id:
            raise ValidationError("core_business_id does not match X-Booking-Business-ID.")
        core_business_id = scoped_business_id or requested_business_id
        if not core_business_id:
            raise ValidationError({"core_business_id": "Required when X-Booking-Business-ID is not supplied."})
        hotel = Hotel.objects.filter(core_business_id=core_business_id).first()
        if not hotel:
            raise NotFound("Hotel is not synced in the booking engine.")

        target_date = data.get("date") or timezone.localdate()
        payload = self.build_board(hotel, target_date, data)
        compact_rooms = {room["id"]: self.compact_room(room) for room in payload["rooms"]}
        payload["rooms"] = list(compact_rooms.values())
        for floor in payload["floors"]:
            floor["rooms"] = [compact_rooms[room["id"]] for room in floor["rooms"]]
        return success(payload)

    @staticmethod
    def compact_room(room):
        fields = ("id", "core_physical_room_id", "building_id", "floor_id",
                  "room_number", "building", "is_hourly", "timeline", "timeline_text",
                  "next_reservations", "room_type", "assignment", "current_booking",
                  "operational_status", "display_status")
        data = {field: room[field] for field in fields}
        data["room_type"] = {field: room["room_type"][field]
                             for field in ("id", "core_room_type_id", "name")}
        return data

    def build_board(self, hotel, target_date, data, *, room_id=None):
        """Shared board projection; a detail request evaluates only its scoped room."""
        rooms = PhysicalRoom.objects.filter(hotel=hotel).select_related("room_type", "hourly_config").prefetch_related(
            Prefetch(
                "room_type__rate_plans",
                queryset=RatePlan.objects.filter(is_active=True).order_by("-is_default", "guest_market", "id"),
                to_attr="room_board_rate_plans",
            )
        )
        if room_id is None:
            rooms = rooms.filter(is_active=True).exclude(hourly_config__is_active=True)
        else:
            rooms = rooms.filter(pk=room_id)
        if data.get("building_id"):
            rooms = rooms.filter(core_building_id=data["building_id"])
        elif data.get("building"):
            rooms = rooms.filter(building=data["building"])
        if data.get("floor_id"):
            rooms = rooms.filter(core_floor_id=data["floor_id"])
        elif data.get("floor"):
            rooms = rooms.filter(floor=data["floor"])
        rooms = list(rooms.order_by("building", "room_number", "id"))
        rooms.sort(key=lambda room: ((room.building or ''), floor_sort_key(room.floor), room.room_number, room.id))
        room_ids = [room.id for room in rooms]
        latest_status_events = {}
        for event in PhysicalRoomActionHistory.objects.filter(
            physical_room_id__in=room_ids,
            action__in=[
                PhysicalRoomActionHistory.Action.CHECKED_OUT,
                PhysicalRoomActionHistory.Action.CLEANING_STARTED,
                PhysicalRoomActionHistory.Action.CLEANING_COMPLETED,
                PhysicalRoomActionHistory.Action.OUT_OF_SERVICE_STARTED,
                PhysicalRoomActionHistory.Action.OUT_OF_SERVICE_ENDED,
                PhysicalRoomActionHistory.Action.STATUS_CHANGED,
            ],
        ).order_by("-created_at", "-id"):
            latest_status_events.setdefault((event.physical_room_id, event.action), event)

        # PMS reservations always use physical assignments, independently of
        # the hotel's OTA inventory mode (including after a mode change).
        active_assignments = RoomAssignment.objects.filter(
            Q(booking_room__booking__inventory_mode=hotel.inventory_mode)
            | Q(booking_room__booking__source=Booking.Source.PMS),
            physical_room_id__in=room_ids,
            released_at__isnull=True,
            booking_room__booking__status__in=[Booking.Status.CONFIRMED, Booking.Status.CHECKED_IN],
            booking_room__booking__check_in__lte=target_date,
            booking_room__booking__check_out__gt=target_date,
        ).select_related(
            "physical_room",
            "booking_room__room_type",
            "booking_room__rate_plan",
            "booking_room__meal_plan_link",
            "booking_room__meal_plan_link__meal_plan",
            "booking_room__booking",
        ).prefetch_related(
            "booking_room__nights",
            "booking_room__booking__payments",
            "booking_room__booking__guests__identity_documents",
        ).order_by("assigned_at", "id")
        if hotel.inventory_mode == Hotel.InventoryMode.ROOM_TYPE_COUNT:
            active_assignments = active_assignments.filter(
                booking_room__booking__source=Booking.Source.PMS,
            )
        assignment_by_room = {assignment.physical_room_id: assignment for assignment in active_assignments}
        checked_in_assignments = RoomAssignment.objects.filter(
            physical_room_id__in=room_ids,
            released_at__isnull=True,
            booking_room__booking__status=Booking.Status.CHECKED_IN,
        ).select_related(
            "physical_room", "booking_room__room_type", "booking_room__rate_plan",
            "booking_room__meal_plan_link", "booking_room__meal_plan_link__meal_plan",
            "booking_room__booking",
        ).prefetch_related(
            "booking_room__nights", "booking_room__booking__payments",
            "booking_room__booking__guests__identity_documents",
        ).order_by("assigned_at", "id")
        # An actual active stay has precedence over a date-based reservation.
        for checked_in_assignment in checked_in_assignments:
            assignment_by_room[checked_in_assignment.physical_room_id] = checked_in_assignment

        future_assignments = RoomAssignment.objects.filter(
            Q(booking_room__booking__inventory_mode=hotel.inventory_mode)
            | Q(booking_room__booking__source=Booking.Source.PMS),
            physical_room_id__in=room_ids,
            released_at__isnull=True,
            booking_room__booking__status=Booking.Status.CONFIRMED,
            booking_room__booking__check_in__gte=target_date,
        ).select_related(
            "booking_room__rate_plan",
            "booking_room__room_type",
            "booking_room__booking",
        ).prefetch_related(
            "booking_room__nights",
            "booking_room__booking__rooms",
            "booking_room__booking__guests",
            "booking_room__booking__payments",
            "booking_room__booking__invoices",
        ).order_by("booking_room__booking__check_in", "assigned_at", "id")
        if hotel.inventory_mode == Hotel.InventoryMode.ROOM_TYPE_COUNT:
            future_assignments = future_assignments.filter(
                booking_room__booking__source=Booking.Source.PMS,
            )
        next_assignments_by_room = defaultdict(list)
        for future_assignment in future_assignments:
            next_assignments_by_room[future_assignment.physical_room_id].append(future_assignment)

        released_assignments = RoomAssignment.objects.filter(
            physical_room_id__in=room_ids,
            released_at__isnull=False,
            booking_room__booking__inventory_mode=hotel.inventory_mode,
            booking_room__booking__status=Booking.Status.CHECKED_OUT,
            booking_room__booking__check_out=target_date,
        ).select_related(
            "booking_room__room_type",
            "booking_room__booking",
        ).order_by("-released_at", "-id")
        if hotel.inventory_mode == Hotel.InventoryMode.ROOM_TYPE_COUNT:
            released_assignments = released_assignments.filter(
                booking_room__booking__source=Booking.Source.PMS,
            )
        last_checkout_assignment_by_room = {}
        for released_assignment in released_assignments:
            last_checkout_assignment_by_room.setdefault(released_assignment.physical_room_id, released_assignment)

        block_by_room = {}
        upcoming_blocks_by_room = defaultdict(list)
        room_blocks = PhysicalRoomBlock.objects.filter(
            physical_room_id__in=room_ids,
            is_active=True,
            end_date__gte=target_date,
        ).order_by("start_date", "end_date", "id")
        for block in room_blocks:
            if block.start_date <= target_date <= block.end_date:
                block_by_room.setdefault(block.physical_room_id, block)
            elif block.start_date > target_date:
                upcoming_blocks_by_room[block.physical_room_id].append(block)

        counts = {status_name: 0 for status_name in ["available", "reserved", "occupied", "cleaning", "out_of_service", "blocked"]}
        floors = {}
        room_rows = []
        for room in rooms:
            assignment = assignment_by_room.get(room.id)
            if room.status == PhysicalRoom.Status.OUT_OF_SERVICE:
                display_status = "out_of_service"
            elif assignment and assignment.booking_room.booking.status == Booking.Status.CHECKED_IN:
                display_status = "occupied"
            elif room.id in block_by_room:
                display_status = "blocked"
            elif room.status == PhysicalRoom.Status.CLEANING:
                display_status = "cleaning"
            elif assignment:
                display_status = "reserved"
            elif room.status == PhysicalRoom.Status.OCCUPIED:
                display_status = "occupied"
            else:
                display_status = "available"
            counts[display_status] += 1
            if display_status == "cleaning":
                status_event = (
                    latest_status_events.get((room.id, PhysicalRoomActionHistory.Action.CLEANING_STARTED))
                    or latest_status_events.get((room.id, PhysicalRoomActionHistory.Action.CHECKED_OUT))
                )
            elif display_status == "out_of_service":
                status_event = latest_status_events.get(
                    (room.id, PhysicalRoomActionHistory.Action.OUT_OF_SERVICE_STARTED)
                )
            else:
                status_event = None
            timeline = self.build_room_timeline(
                display_status=display_status,
                target_date=target_date,
                assignment=assignment,
                next_assignments=next_assignments_by_room.get(room.id, []),
                checkout_assignment=last_checkout_assignment_by_room.get(room.id),
                status_event=status_event,
                current_block=block_by_room.get(room.id),
            )
            floor_key = (
                room.core_building_id or room.building or "Unspecified",
                room.core_floor_id or room.floor or "Unspecified",
            )
            floor_summary = floors.setdefault(floor_key, {
                "building_id": room.core_building_id,
                "building": room.building,
                "floor_id": room.core_floor_id,
                "floor": room.floor,
                "total_rooms": 0,
                "counts": {name: 0 for name in counts},
                "rooms": [],
            })
            floor_summary["total_rooms"] += 1
            floor_summary["counts"][display_status] += 1

            assignment_data = None
            if assignment:
                booking_room = assignment.booking_room
                booking = booking_room.booking
                night = next((item for item in booking_room.nights.all() if item.stay_date == target_date), None)
                if booking.amount_paid <= 0:
                    payment_status = "unpaid"
                elif booking.amount_paid >= booking.grand_total:
                    payment_status = "paid"
                else:
                    payment_status = "partially_paid"
                assignment_data = {
                    "assignment_id": assignment.id,
                    "booking_id": booking.id,
                    "booking_reference": booking.reference,
                    "booking_status": booking.status,
                    **booking.hotel_ota_status_payload,
                    "source": booking.source,
                    "source_name": booking.source_name,
                    "booking_room_id": booking_room.id,
                    "contact_name": booking.contact_name,
                    "contact_phone": booking.contact_phone,
                    "check_in": booking.check_in,
                    "check_out": booking.check_out,
                    "nights": booking.nights,
                    "currency": booking.currency,
                    "unit_price": night.unit_price if night else None,
                    "room_total": booking_room.total,
                    "payment_status": payment_status,
                    "amount_paid": booking.amount_paid,
                    "grand_total": booking.price_before_coupon,
                    "special_request": booking.special_request,
                }
            room_data = {
                "id": room.id,
                "core_physical_room_id": room.core_physical_room_id,
                "booking_id": assignment.booking_room.booking_id if assignment else None,
                "building_id": room.core_building_id,
                "floor_id": room.core_floor_id,
                "room_number": room.room_number,
                "building": room.building,
                "floor": room.floor,
                **self.serialize_physical_room_details(room),
                # "core_snapshot": room.core_snapshot,
                "operational_status": room.status,
                "display_status": display_status,
                "ota_enabled": room.ota_enabled,
                "is_ota_selected": room.ota_enabled,
                "ota_sale_open": room.ota_sale_open,
                "ota_sale_status": (
                    "not_selected" if not room.ota_enabled
                    else "open" if room.ota_sale_open
                    else "closed"
                ),
                "block": PhysicalRoomBlockSerializer(block_by_room[room.id]).data if room.id in block_by_room else None,
                **self.serialize_room_block_state(
                    target_date=target_date,
                    current_block=block_by_room.get(room.id),
                    upcoming_blocks=upcoming_blocks_by_room.get(room.id, []),
                ),
                "status_note": room.note,
                "oos_note": room.note if room.status == PhysicalRoom.Status.OUT_OF_SERVICE else None,
                "timeline": timeline,
                "timeline_text": timeline["text"],
                "next_reservations": self.serialize_next_reservations(
                    next_assignments_by_room.get(room.id, [])
                ),
                "room_type": self.serialize_room_board_room_type(room.room_type),
                "assignment": assignment_data,
                "current_booking": self.serialize_room_board_current_booking(assignment) if assignment else None,
            }
            floor_summary["rooms"].append(room_data)
            room_rows.append(room_data)

        room_type_ids = {room.room_type_id for room in rooms}
        confirmed_rooms = BookingRoom.objects.filter(
            booking__hotel=hotel,
            booking__inventory_mode=hotel.inventory_mode,
            booking__status=Booking.Status.CONFIRMED,
            booking__check_in__lte=target_date,
            booking__check_out__gt=target_date,
            room_type_id__in=room_type_ids,
        ).select_related("booking", "room_type").prefetch_related(
            Prefetch("assignments", queryset=RoomAssignment.objects.filter(released_at__isnull=True))
        )
        if hotel.inventory_mode == Hotel.InventoryMode.ROOM_TYPE_COUNT:
            confirmed_rooms = confirmed_rooms.filter(
                booking__source=Booking.Source.PMS,
            )
        unassigned = []
        for booking_room in confirmed_rooms:
            remaining = booking_room.quantity - len(booking_room.assignments.all())
            if remaining > 0:
                unassigned.append({
                    "booking_id": booking_room.booking_id,
                    "booking_reference": booking_room.booking.reference,
                    "source": booking_room.booking.source,
                    "source_name": booking_room.booking.source_name,
                    "booking_room_id": booking_room.id,
                    "room_type_id": booking_room.room_type_id,
                    "room_type_name": booking_room.room_type.name,
                    "quantity_unassigned": remaining,
                    "check_in": booking_room.booking.check_in,
                    "check_out": booking_room.booking.check_out,
                    "contact_name": booking_room.booking.contact_name,
                    "preference_snapshot": booking_room.preference_snapshot,
                })

        return {
            "date": target_date,
            "hotel": PublicHotelSerializer(hotel).data,
            "summary": {
                "buildings": len({room.core_building_id or room.building or "Unspecified" for room in rooms}),
                "floors": len(floors),
                "total_rooms": len(rooms),
                **counts,
                "unassigned_bookings": sum(item["quantity_unassigned"] for item in unassigned),
            },
            "floors": list(floors.values()),
            "rooms": room_rows,
            "unassigned": unassigned,
        }

    def serialize_physical_room_details(self, room):
        from booking.pms_room_access import is_hourly_room
        hourly = is_hourly_room(room)
        snapshot = room.core_snapshot or {}
        room_type_snapshot = snapshot.get("room_type") or {}
        beds = snapshot.get("beds") or []
        bed_types = [
            bed.get("bed_type")
            for bed in beds
            if isinstance(bed, dict) and bed.get("bed_type")
        ]
        room_view = snapshot.get("room_view") or snapshot.get("view")
        room_views = snapshot.get("room_views") or ([room_view] if room_view else [])
        bath_type = snapshot.get("bath_type")
        bath_types = snapshot.get("bath_types") or ([bath_type] if bath_type else [])
        room_standard = snapshot.get("room_standard") or room_type_snapshot.get("room_standard")
        extra_bed_quantity = (
            snapshot.get("extra_bed_quantity")
            if snapshot.get("extra_bed_quantity") is not None
            else snapshot.get("extra_bed_count", 0)
        )
        return {
            "is_hourly": hourly,
            "pms_actions_allowed": not hourly,
            "room_standard": room_standard,
            "room_standard_id": (
                room_standard.get("id") if isinstance(room_standard, dict) else None
            ),
            "room_view": room_view,
            "view": room_view,
            "room_views": room_views,
            "bath_type": bath_type,
            "bath_types": bath_types,
            "beds": beds,
            "bed_type": snapshot.get("bed_type") or (bed_types[0] if bed_types else None),
            "bed_types": bed_types,
            "room_area": snapshot.get("room_area"),
            "area_unit": snapshot.get("area_unit"),
            "size_sqft": snapshot.get("size_sqft") or (
                snapshot.get("room_area") if snapshot.get("area_unit") == "sqft" else None
            ),
            "extra_bed_available": bool(snapshot.get("extra_bed_available", False)),
            "extra_bed_quantity": int(extra_bed_quantity or 0),
        }

    def serialize_room_block_state(self, *, target_date, current_block=None, upcoming_blocks=None):
        upcoming_blocks = upcoming_blocks or []
        upcoming_block = upcoming_blocks[0] if upcoming_blocks else None
        current_data = PhysicalRoomBlockSerializer(current_block).data if current_block else None
        upcoming_data = PhysicalRoomBlockSerializer(upcoming_block).data if upcoming_block else None
        upcoming_list = PhysicalRoomBlockSerializer(upcoming_blocks, many=True).data
        if current_block:
            return {
                "block_status": "currently_blocked",
                "current_block": current_data,
                "upcoming_block": upcoming_data,
                "upcoming_blocks": upcoming_list,
                "block_timeline": {
                    "text": (
                        f"Blocked: {current_block.start_date.isoformat()} "
                        f"to {current_block.end_date.isoformat()}"
                    ),
                    "start_date": current_block.start_date,
                    "end_date": current_block.end_date,
                    "days_until_block": 0,
                    "blocked_days": (current_block.end_date - current_block.start_date).days + 1,
                },
            }
        if upcoming_block:
            days_until_block = (upcoming_block.start_date - target_date).days
            return {
                "block_status": "upcoming_block",
                "current_block": None,
                "upcoming_block": upcoming_data,
                "upcoming_blocks": upcoming_list,
                "block_timeline": {
                    "text": (
                        f"Block starts {upcoming_block.start_date.isoformat()} "
                        f"and ends {upcoming_block.end_date.isoformat()}"
                    ),
                    "start_date": upcoming_block.start_date,
                    "end_date": upcoming_block.end_date,
                    "days_until_block": days_until_block,
                    "blocked_days": (upcoming_block.end_date - upcoming_block.start_date).days + 1,
                },
            }
        return {
            "block_status": "none",
            "current_block": None,
            "upcoming_block": None,
            "upcoming_blocks": [],
            "block_timeline": None,
        }

    def serialize_next_reservations(self, assignments):
        reservations = []
        seen_booking_ids = set()
        for assignment in assignments:
            booking = assignment.booking_room.booking
            if booking.id in seen_booking_ids:
                continue
            seen_booking_ids.add(booking.id)
            booking_room = assignment.booking_room
            guests = list(booking.guests.all())
            primary_guest = next((guest for guest in guests if guest.is_primary), guests[0] if guests else None)
            booking_rooms = list(booking.rooms.all())
            amount_due = max(booking.grand_total - booking.amount_paid, Decimal("0"))
            first_night = next(iter(booking_room.nights.all()), None)
            reservations.append({
                "assignment_id": assignment.id,
                "booking_id": booking.id,
                "booking_reference": booking.reference,
                "booking_status": booking.status,
                **booking.hotel_ota_status_payload,
                "source": booking.source,
                "source_name": booking.source_name,
                "guest_market": booking.guest_market,
                "contact_name": booking.contact_name,
                "contact_phone": booking.contact_phone,
                "guest_name": primary_guest.name if primary_guest else booking.contact_name,
                "guest_phone": primary_guest.phone if primary_guest and primary_guest.phone else booking.contact_phone,
                "primary_guest": {
                    "id": primary_guest.id,
                    "name": primary_guest.name,
                    "phone": primary_guest.phone,
                } if primary_guest else None,
                "check_in": booking.check_in,
                "check_out": booking.check_out,
                "nights": booking.nights,
                "adults": booking_room.adults,
                "children": booking_room.children,
                "extra_beds": booking_room.extra_beds,
                "guest_count": booking_room.adults + booking_room.children,
                "room_quantity": booking_room.quantity,
                "booking_room_id": booking_room.id,
                "room_type_id": booking_room.room_type_id,
                "room_type_name": booking_room.room_type.name,
                "rate_plan_id": booking_room.rate_plan_id,
                "rate_plan_name": booking_room.rate_plan.name,
                "nightly_price": first_night.unit_price if first_night else None,
                "room_total": booking_room.total,
                "currency": booking.currency,
                "grand_total": booking.price_before_coupon,
                "formatted_grand_total": format_money(booking.price_before_coupon, booking.currency),
                "amount_paid": booking.amount_paid,
                "amount_due": amount_due,
                "payment_status": (
                    "paid" if amount_due == 0
                    else "partially_paid" if booking.amount_paid > 0
                    else "unpaid"
                ),
                "invoice_count": len(booking.invoices.all()),
                "receipt_count": len([
                    payment for payment in booking.payments.all()
                    if payment.receipt_number
                ]),
                "total_rooms": sum(room.quantity for room in booking_rooms),
            })
        return reservations

    def build_room_timeline(
        self, *, display_status, target_date, assignment=None,
        next_assignments=None, checkout_assignment=None, status_event=None,
        current_block=None,
    ):
        next_assignments = next_assignments or []
        next_reservations = self.serialize_next_reservations(next_assignments)
        base = {
            "type": display_status,
            "text": "",
            "stay_nights": None,
            "reserved_nights": None,
            "vacant_days": None,
            "next_reserved": None,
            "next_reservations": next_reservations,
            "checkout": None,
        }

        if display_status == "occupied" and assignment:
            booking = assignment.booking_room.booking
            stay_nights = max(booking.nights, 0)
            base.update({
                "text": f"Stay: {stay_nights} {_pluralize_night_label(stay_nights)}",
                "stay_nights": stay_nights,
                "checkout": {
                    "date": booking.check_out,
                    "label": "Check-out",
                },
            })
            return base

        if display_status == "reserved" and assignment:
            booking = assignment.booking_room.booking
            reserved_nights = max(booking.nights, 0)
            base.update({
                "text": f"Reserved: {reserved_nights} {_pluralize_night_label(reserved_nights)}",
                "reserved_nights": reserved_nights,
                "next_reserved": {
                    "booking_id": booking.id,
                    "booking_reference": booking.reference,
                    "source": booking.source,
                    "source_name": booking.source_name,
                    "check_in": booking.check_in,
                    "check_out": booking.check_out,
                    "nights": reserved_nights,
                },
            })
            return base

        if display_status == "cleaning":
            checkout_booking = checkout_assignment.booking_room.booking if checkout_assignment else None
            checkout_data = None
            if checkout_assignment:
                checkout_data = {
                    "booking_id": checkout_booking.id,
                    "booking_reference": checkout_booking.reference,
                    "source": checkout_booking.source,
                    "source_name": checkout_booking.source_name,
                    "check_out": checkout_booking.check_out,
                    "released_at": checkout_assignment.released_at,
                }
            checked_out_at = None
            if status_event:
                checked_out_at = (status_event.metadata or {}).get("checked_out_at")
                checked_out_at = checked_out_at or status_event.created_at.isoformat()
            base.update({
                "text": f"Cleaning | Checked out: {checked_out_at}" if checked_out_at else "Cleaning",
                "checkout": checkout_data,
                "status_since": status_event.created_at if status_event else None,
            })
            return base

        if display_status == "available":
            if next_assignments:
                next_booking = next_assignments[0].booking_room.booking
                vacant_days = max((next_booking.check_in - target_date).days, 0)
                reserved_nights = max(next_booking.nights, 0)
                base.update({
                    "text": f"Vacant: {vacant_days} {_pluralize_day_label(vacant_days)} | Reserved: {reserved_nights} {_pluralize_night_label(reserved_nights)}",
                    "vacant_days": vacant_days,
                    "reserved_nights": reserved_nights,
                    "next_reserved": {
                        "booking_id": next_booking.id,
                        "booking_reference": next_booking.reference,
                        "source": next_booking.source,
                        "source_name": next_booking.source_name,
                        "check_in": next_booking.check_in,
                        "check_out": next_booking.check_out,
                        "nights": reserved_nights,
                    },
                })
            else:
                base["text"] = "Vacant"
            return base

        if display_status == "out_of_service":
            since = status_event.created_at if status_event else None
            base["text"] = f"Out of service since {since.isoformat()}" if since else "Out of service"
            base["status_since"] = since
            return base

        if display_status == "blocked":
            if current_block:
                base.update({
                    "text": (
                        f"Blocked: {current_block.start_date.isoformat()} "
                        f"to {current_block.end_date.isoformat()}"
                    ),
                    "block": {
                        "id": current_block.id,
                        "start_date": current_block.start_date.isoformat(),
                        "end_date": current_block.end_date.isoformat(),
                        "note": current_block.note,
                    },
                })
            else:
                base["text"] = "Blocked"
            return base

        base["text"] = display_status.replace("_", " ").title()
        return base

    def serialize_room_board_room_type(self, room_type):
        rate_plans = list(getattr(room_type, "room_board_rate_plans", None) or room_type.rate_plans.filter(is_active=True).order_by("-is_default", "guest_market", "id"))
        primary_rate_plan = next((rate_plan for rate_plan in rate_plans if rate_plan.is_default), None) or (rate_plans[0] if rate_plans else None)
        breakfast_cache = getattr(self, "_room_board_breakfast_cache", None)
        if breakfast_cache is None:
            breakfast_cache = self._room_board_breakfast_cache = {}
        if room_type.id not in breakfast_cache:
            breakfast_cache[room_type.id] = RoomTypeSerializer().get_breakfast(room_type)
        snapshot = room_type.core_snapshot or {}
        photos = snapshot.get("photos") or []
        beds = snapshot.get("beds") or []
        bed_types = [
            bed.get("bed_type")
            for bed in beds
            if isinstance(bed, dict) and bed.get("bed_type")
        ]
        bed_type = snapshot.get("bed_type") or (bed_types[0] if bed_types else None)

        return {
            "id": room_type.id,
            "core_room_type_id": room_type.core_room_type_id,
            "name": room_type.name,
            "room_type_name": room_type.name,
            "description": room_type.description,
            "cover_image_url": room_type.cover_image_url,
            "photos": photos,
            "beds": beds,
            "bed_type": bed_type,
            "bed_types": bed_types,
            "room_area": snapshot.get("room_area"),
            "room_area_from": snapshot.get("room_area_from"),
            "room_area_to": snapshot.get("room_area_to"),
            "area_unit": snapshot.get("area_unit"),
            "size_sqft": snapshot.get("size_sqft"),
            "max_adults": room_type.max_adults,
            "max_children": room_type.max_children,
            "max_occupancy": room_type.max_occupancy,
            "extra_bed_quantity": (
                snapshot.get("extra_bed_quantity")
                if snapshot.get("extra_bed_quantity") is not None
                else snapshot.get("extra_bed_count", 0)
            ),
            "default_inventory": room_type.default_inventory,
            "booking_enabled": room_type.booking_enabled,
            "breakfast": breakfast_cache[room_type.id],
            "price": self.serialize_room_board_rate_plan(primary_rate_plan),
            "rate_plans": [self.serialize_room_board_rate_plan(rate_plan) for rate_plan in rate_plans],
        }

    def serialize_room_board_current_booking(self, assignment):
        booking_room = assignment.booking_room
        booking = booking_room.booking
        meal_plan_link = booking_room.meal_plan_link
        meal_plan = meal_plan_link.meal_plan if meal_plan_link else None

        if booking.amount_paid <= 0:
            payment_status = "unpaid"
        elif booking.amount_paid >= booking.grand_total:
            payment_status = "paid"
        else:
            payment_status = "partially_paid"
        guests = list(booking.guests.all())
        primary_guest = next((guest for guest in guests if guest.is_primary), guests[0] if guests else None)
        payments = list(booking.payments.all())

        def serialize_guest(guest):
            return {
                "id": guest.id,
                "name": guest.name,
                "phone": guest.phone,
                "email": guest.email,
                "nationality": guest.nationality,
                "nrc_number": guest.nrc_number,
                "passport_number": guest.passport_number,
                "identity_type": guest.identity_type,
                "identity_number": guest.identity_number,
                "is_primary": guest.is_primary,
                "documents": [
                    {
                        "id": document.id,
                        "document_type": document.document_type,
                        "document_number": document.document_number,
                        "file_url": document.file.url if document.file else None,
                        "is_verified": document.is_verified,
                        "verified_at": document.verified_at,
                        "uploaded_at": document.uploaded_at,
                    }
                    for document in guest.identity_documents.all()
                ],
            }

        return {
            "id": booking.id,
            "reference": booking.reference,
            "public_token": booking.public_token,
            "status": booking.status,
            "source": booking.source,
            "source_name": booking.source_name,
            "payment_status": payment_status,
            "check_in": booking.check_in,
            "check_out": booking.check_out,
            "nights": booking.nights,
            "guest_market": booking.guest_market,
            "contact": {
                "name": booking.contact_name,
                "phone": booking.contact_phone,
                "email": booking.contact_email,
            },
            "primary_guest": serialize_guest(primary_guest) if primary_guest else None,
            "guests": [serialize_guest(guest) for guest in guests],
            "guest_count": {
                "adults": booking_room.adults,
                "children": booking_room.children,
                "total": booking_room.adults + booking_room.children,
            },
            "booking_room": {
                "id": booking_room.id,
                "quantity": booking_room.quantity,
                "adults": booking_room.adults,
                "children": booking_room.children,
                "extra_beds": booking_room.extra_beds,
                "preference_snapshot": booking_room.preference_snapshot,
                "room_type": {
                    "id": booking_room.room_type_id,
                    "core_room_type_id": booking_room.room_type.core_room_type_id,
                    "name": booking_room.room_type.name,
                },
                "rate_plan": {
                    "id": booking_room.rate_plan_id,
                    "code": booking_room.rate_plan.code,
                    "name": booking_room.rate_plan.name,
                    "guest_market": booking_room.rate_plan.guest_market,
                },
                "meal_plan": {
                    "id": meal_plan.id,
                    "name": meal_plan.name,
                    "is_included": meal_plan_link.is_included,
                    "is_default": meal_plan_link.is_default,
                } if meal_plan else None,
                "breakfast": booking_room.breakfast_snapshot,
                "breakfast_total": booking_room.breakfast_total,
            },
            "amount": {
                "currency": booking.currency,
                "room_total": booking.room_total,
                "add_on_total": booking.add_on_total,
                "tax_total": booking.tax_total,
                "discount_total": booking.discount_total,
                "grand_total": booking.price_before_coupon,
                "amount_paid": booking.amount_paid,
                "amount_due": max(booking.grand_total - booking.amount_paid, 0),
            },
            "payments": [
                {
                    "id": payment.id,
                    "provider": payment.provider,
                    "status": payment.status,
                    "amount": payment.amount,
                    "refunded_amount": payment.refunded_amount,
                    "paid_at": payment.paid_at,
                }
                for payment in payments
            ],
            "special_request": booking.special_request,
            "assignment_id": assignment.id,
            "assigned_at": assignment.assigned_at,
        }

    def serialize_room_board_rate_plan(self, rate_plan):
        if not rate_plan:
            return None
        from booking.room_pricing import extra_bed_amounts
        extra_base, extra_usd = extra_bed_amounts(
            rate_plan.room_type, 'foreign' if rate_plan.guest_market == 'foreign' else 'local',
        )
        return {
            "id": rate_plan.id,
            "code": rate_plan.code,
            "name": rate_plan.name,
            "guest_market": rate_plan.guest_market,
            "currency": rate_plan.currency,
            "base_price": rate_plan.base_price,
            "usd_display_price": rate_plan.usd_display_price,
            "default_price": rate_plan.default_price,
            "extra_bed_base_price": extra_base,
            "extra_bed_usd_display_price": extra_usd,
            "breakfast_included": rate_plan.breakfast_included,
            "refundable": rate_plan.refundable,
            "is_default": rate_plan.is_default,
        }


class IntegrationStatusView(APIView):
    permission_classes = [HasBookingAdminKey]
    business_scoped = True

    def get(self, request):
        scoped_business_id = getattr(request, "booking_core_business_id", None)
        raw_business_id = request.query_params.get("core_business_id")
        try:
            requested_business_id = int(raw_business_id) if raw_business_id else None
        except (TypeError, ValueError):
            raise ValidationError({"core_business_id": "Must be a positive integer."})
        if scoped_business_id and requested_business_id and scoped_business_id != requested_business_id:
            raise ValidationError("core_business_id does not match X-Booking-Business-ID.")
        core_business_id = scoped_business_id or requested_business_id
        if not core_business_id:
            raise ValidationError({"core_business_id": "Required when X-Booking-Business-ID is not supplied."})
        hotel = Hotel.objects.filter(core_business_id=core_business_id).first()
        latest_event = CoreIntegrationEvent.objects.filter(core_business_id=core_business_id).order_by("-processed_at").first()
        if not hotel:
            return success({
                "core_business_id": core_business_id,
                "status": "not_synced",
                "hotel": None,
                "latest_event": None,
            })
        return success({
            "core_business_id": core_business_id,
            "status": "active" if hotel.is_active else "disabled",
            "last_synced_at": hotel.synced_at,
            "hotel": PublicHotelSerializer(hotel).data,
            "counts": {
                "room_types": hotel.room_types.filter(core_active=True).count(),
                "physical_rooms": hotel.physical_rooms.filter(is_active=True).count(),
                "active_rate_plans": RatePlan.objects.filter(room_type__hotel=hotel, is_active=True).count(),
            },
            "latest_event": {
                "event_id": latest_event.event_id,
                "event_type": latest_event.event_type,
                "processed_at": latest_event.processed_at,
            } if latest_event else None,
        })


class CoreSyncView(APIView):
    permission_classes = [HasBookingAdminKey]

    def post(self, request, core_business_id):
        return success(sync_business_from_core(core_business_id))


class OTAHotelNotificationView(APIView):
    """Business-scoped OTA notification list backed by Visit77 Core."""

    permission_classes = [HasBookingAdminKey]
    business_scoped = True

    @staticmethod
    def _hotel(request):
        core_business_id = getattr(request, "booking_core_business_id", None)
        if not core_business_id:
            raise ValidationError({"core_business_id": "X-Booking-Business-ID is required."})
        hotel = Hotel.objects.filter(core_business_id=core_business_id).first()
        if not hotel:
            raise NotFound("Hotel is not synced in the booking engine.")
        if hotel.package not in [Hotel.Package.OTA, Hotel.Package.OTA_PMS]:
            raise PermissionDenied("OTA notifications are only available for OTA or OTA + PMS packages.")
        return hotel

    def get(self, request):
        hotel = self._hotel(request)
        queryset = OTABookingNotification.objects.filter(
            hotel=hotel,
            is_deleted=False,
            event_type=OTABookingNotification.EventType.NEW,
            booking__status__in=[
                Booking.Status.CONFIRMED,
                Booking.Status.CHECKED_IN,
                Booking.Status.CHECKED_OUT,
            ],
        ).select_related("booking", "hotel").prefetch_related(
            "booking__rooms__room_type",
            "booking__rooms__assignments__physical_room",
        )
        category = request.query_params.get("category", "ota")
        category_map = {
            "bookings": OTABookingNotification.EventType.NEW,
            "updated": OTABookingNotification.EventType.UPDATED,
            "cancelled": OTABookingNotification.EventType.CANCELLED,
        }
        if category in category_map:
            queryset = queryset.filter(event_type=category_map[category])
        elif category != "ota":
            raise ValidationError({"category": "Use ota, bookings, updated, or cancelled."})
        if request.query_params.get("read") in {"true", "false"}:
            queryset = queryset.filter(read=request.query_params["read"] == "true")
        try:
            limit = min(max(int(request.query_params.get("limit", 20)), 1), 100)
            offset = int(request.query_params.get("offset", 1))
        except (TypeError, ValueError):
            raise ValidationError({"pagination": "limit and offset must be integers."})
        if offset < 1:
            raise ValidationError({"offset": "Must be a page number starting from 1."})
        count = queryset.count()
        unread_count = queryset.filter(read=False).count()
        start = (offset - 1) * limit
        results = [self._serialize(item) for item in queryset[start:start + limit]]
        return success({
            "count": count,
            "unread_count": unread_count,
            "limit": limit,
            "offset": offset,
            "total_pages": (count + limit - 1) // limit,
            "results": results,
        })

    @staticmethod
    def _serialize(notification):
        noti_type = {
            OTABookingNotification.EventType.NEW: "ota_booking",
            OTABookingNotification.EventType.UPDATED: "ota_updated",
            OTABookingNotification.EventType.CANCELLED: "ota_cancelled",
        }[notification.event_type]
        payload = ota_notification_payload(notification.booking, notification.payload)
        return {
            "id": notification.id,
            "hotel_id": notification.hotel_id,
            "business_id": notification.hotel.core_business_id,
            "body": notification.body,
            "noti_type": noti_type,
            "read": notification.read,
            "image": None,
            "from_user": None,
            "to_user": None,
            "to_page": notification.hotel.core_business_id,
            "blog": None,
            "payload": json.dumps(payload, default=str),
            "payload_data": payload,
            "created": notification.created_at,
            "updated": notification.updated_at,
            "is_deleted": notification.is_deleted,
        }


class OTAHotelNotificationReadView(APIView):
    permission_classes = [HasBookingAdminKey]
    business_scoped = True

    def post(self, request, notification_id):
        hotel = OTAHotelNotificationView._hotel(request)
        notification = OTABookingNotification.objects.select_related(
            "booking", "hotel",
        ).prefetch_related(
            "booking__rooms__room_type",
            "booking__rooms__assignments__physical_room",
        ).filter(id=notification_id, hotel=hotel, is_deleted=False).first()
        if not notification:
            raise NotFound("Notification not found.")
        if not notification.read:
            notification.read = True
            notification.save(update_fields=["read", "updated_at"])
        return success(OTAHotelNotificationView._serialize(notification))


class OTAHotelNotificationDetailView(APIView):
    permission_classes = [HasBookingAdminKey]
    business_scoped = True

    def delete(self, request, notification_id):
        hotel = OTAHotelNotificationView._hotel(request)
        notification = OTABookingNotification.objects.filter(
            id=notification_id,
            hotel=hotel,
            is_deleted=False,
        ).first()
        if not notification:
            raise NotFound("Notification not found.")
        notification.is_deleted = True
        notification.save(update_fields=["is_deleted", "updated_at"])
        return success([])


class CoreEventView(APIView):
    permission_classes = [HasBookingAdminKey]

    def post(self, request):
        serializer = CoreEventSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        # Claim the inbox event before processing it. get_or_create relies on
        # the unique event_id constraint, so concurrent deliveries of the same
        # Core outbox event cannot both pass an exists-then-create race. Keeping
        # the claim and processing in one transaction also means a failed sync
        # rolls the claim back and Core can safely retry the event.
        with transaction.atomic():
            _, claimed = CoreIntegrationEvent.objects.get_or_create(
                event_id=data["event_id"],
                defaults={
                    "event_type": data["event_type"],
                    "core_business_id": data["business_id"],
                    "payload": data.get("payload", {}),
                },
            )
            if not claimed:
                return success([], extra_dict={"duplicate": True})

            if data["event_type"] in ["direct_booking.revoked", "direct_booking.expired"]:
                deprovision_hotel(data["business_id"])
            elif data["event_type"] == "direct_booking.trial_expired":
                hotel = Hotel.objects.filter(core_business_id=data["business_id"]).first()
                if hotel:
                    snapshot = dict(hotel.access_snapshot or {})
                    trial = dict(snapshot.get("trial") or {})
                    trial.update({"status": "expired", "is_active": False})
                    snapshot["trial"] = trial
                    hotel.access_snapshot = snapshot
                    hotel.save(update_fields=["access_snapshot"])
            elif (
                data["event_type"] == "direct_booking.catalog_changed"
                and (data.get("payload") or {}).get("resource") == "merchant_verification"
            ):
                sync_merchant_verification_from_core(data["business_id"])
            else:
                sync_business_from_core(data["business_id"])
        return success([])


class BusinessScopedQuerysetMixin:
    business_scoped = True
    business_lookup = None

    def scope_queryset(self, queryset):
        core_business_id = getattr(self.request, "booking_core_business_id", None)
        if core_business_id and self.business_lookup:
            return queryset.filter(**{self.business_lookup: core_business_id})
        return queryset

    def get_queryset(self):
        print(self.scope_queryset(super().get_queryset()))
        return self.scope_queryset(super().get_queryset())


class FormattedResponseMixin:
    """Wrap responses produced by DRF's standard CRUD mixins."""

    @staticmethod
    def _formatted_response(response):
        if isinstance(response.data, dict) and {
            "count", "message", "status_code", "data", "error"
        }.issubset(response.data):
            return response
        formatted = success(
            response.data if response.data is not None else [],
            status_code=response.status_code,
            status=response.status_code,
        )
        for header, value in response.items():
            formatted[header] = value
        return formatted

    def list(self, request, *args, **kwargs):
        return self._formatted_response(super().list(request, *args, **kwargs))

    def retrieve(self, request, *args, **kwargs):
        return self._formatted_response(super().retrieve(request, *args, **kwargs))

    def create(self, request, *args, **kwargs):
        return self._formatted_response(super().create(request, *args, **kwargs))

    def update(self, request, *args, **kwargs):
        return self._formatted_response(super().update(request, *args, **kwargs))

    def partial_update(self, request, *args, **kwargs):
        return self._formatted_response(super().partial_update(request, *args, **kwargs))

    def destroy(self, request, *args, **kwargs):
        return self._formatted_response(super().destroy(request, *args, **kwargs))


class AdminModelViewSet(BusinessScopedQuerysetMixin, FormattedResponseMixin, viewsets.ModelViewSet):
    permission_classes = [HasBookingAdminKey]


class InvoiceChargeViewSetBase(AdminModelViewSet):
    business_lookup = "hotel__core_business_id"
    charge_model = None

    def _hotel(self):
        core_business_id = getattr(self.request, "booking_core_business_id", None)
        if core_business_id is None:
            raise PermissionDenied("X-Booking-Business-ID is required.")
        hotel = Hotel.objects.filter(core_business_id=core_business_id).first()
        if hotel is None:
            raise NotFound("Hotel not found for X-Booking-Business-ID.")
        return hotel

    def list(self, request, *args, **kwargs):
        hotel = self._hotel()
        queryset = ensure_charge_records(hotel, self.charge_model)
        serializer = self.get_serializer(queryset, many=True)
        grouped = {
            "service_charge": [],
            "other_charge": [],
            "tax": [],
            "other_tax": [],
        }
        for item in serializer.data:
            grouped[item["charge_kind"]].append(item)
        return success(grouped)

    def _reject_duplicate(self, hotel, attrs, instance=None):
        title = str(attrs.get("title", getattr(instance, "title", ""))).strip()
        duplicate = self.charge_model.objects.filter(
            hotel=hotel,
            title__iexact=title,
        )
        if instance is not None:
            duplicate = duplicate.exclude(pk=instance.pk)
        if duplicate.exists():
            raise ValidationError({"title": "A charge with this name already exists."})

    @transaction.atomic
    def perform_create(self, serializer):
        hotel = self._hotel()
        self._reject_duplicate(hotel, serializer.validated_data)
        serializer.save(hotel=hotel)
        sync_hotel_charge_config(hotel, self.charge_model)

    @transaction.atomic
    def perform_update(self, serializer):
        hotel = self._hotel()
        self._reject_duplicate(hotel, serializer.validated_data, serializer.instance)
        serializer.save()
        sync_hotel_charge_config(hotel, self.charge_model)

    @transaction.atomic
    def perform_destroy(self, instance):
        hotel = instance.hotel
        instance.delete()
        sync_hotel_charge_config(hotel, self.charge_model)

    @transaction.atomic
    def destroy(self, request, *args, **kwargs):
        instance = self.get_object()
        deleted_id = instance.pk
        self.perform_destroy(instance)
        return success({"id": deleted_id})


class OTAInvoiceChargeViewSet(InvoiceChargeViewSetBase):
    queryset = OTAInvoiceCharge.objects.select_related("hotel")
    serializer_class = OTAInvoiceChargeSerializer
    charge_model = OTAInvoiceCharge


class PMSInvoiceChargeViewSet(InvoiceChargeViewSetBase):
    queryset = PMSInvoiceCharge.objects.select_related("hotel")
    serializer_class = PMSInvoiceChargeSerializer
    charge_model = PMSInvoiceCharge


class OTAInventoryClosureViewSet(AdminModelViewSet):
    queryset = OTAInventoryClosure.objects.select_related("room_type", "room_type__hotel")
    serializer_class = OTAInventoryClosureSerializer
    filterset_fields = [
        "room_type", "closure_mode", "start_date", "end_date", "close_all", "reopened_at",
    ]
    business_lookup = "room_type__hotel__core_business_id"

    @staticmethod
    def _sync(room_type, start_date, end_date):
        ensure_daily_inventory_for_room_type(
            room_type,
            start_date=start_date,
            days=((end_date - start_date).days if end_date else None),
        )

    @transaction.atomic
    def perform_create(self, serializer):
        closure = serializer.save(created_by_core_user_id=_core_user_id(self.request))
        self._sync(closure.room_type, closure.start_date, closure.end_date)

    @transaction.atomic
    def perform_update(self, serializer):
        previous_room_type = serializer.instance.room_type
        previous_start = serializer.instance.start_date
        previous_end = serializer.instance.end_date
        closure = serializer.save()
        self._sync(previous_room_type, previous_start, previous_end)
        self._sync(closure.room_type, closure.start_date, closure.end_date)

    @transaction.atomic
    def perform_destroy(self, instance):
        room_type = instance.room_type
        start_date = instance.start_date
        end_date = instance.end_date
        instance.delete()
        self._sync(room_type, start_date, end_date)

    @action(detail=True, methods=["post"])
    @transaction.atomic
    def reopen(self, request, pk=None):
        closure = self.get_queryset().select_for_update().filter(pk=pk).first()
        if closure is None:
            raise NotFound("OTA inventory closure was not found.")
        if closure.closure_mode != OTAInventoryClosure.ClosureMode.CLOSE_NOW:
            raise ValidationError({"closure_mode": "Only a close-now closure can be manually reopened."})
        if closure.reopened_at is not None:
            raise ValidationError({"reopened_at": "This closure has already been reopened."})
        closure.reopened_at = timezone.now()
        closure.save(update_fields=["reopened_at", "updated_at"])
        self._sync(closure.room_type, closure.start_date, None)
        return success(self.get_serializer(closure).data)


class HotelViewSet(BusinessScopedQuerysetMixin, FormattedResponseMixin, mixins.ListModelMixin, mixins.RetrieveModelMixin, mixins.UpdateModelMixin, viewsets.GenericViewSet):
    permission_classes = [HasBookingAdminKey]
    queryset = Hotel.objects.all()
    serializer_class = HotelSerializer
    filterset_fields = ["core_business_id", "is_active"]
    business_lookup = "core_business_id"

    @staticmethod
    def _hotel_from_business_header(request):
        core_business_id = getattr(request, "booking_core_business_id", None)
        if core_business_id is None:
            raise PermissionDenied("X-Booking-Business-ID is required.")
        hotel = Hotel.objects.filter(core_business_id=core_business_id).first()
        if hotel is None:
            raise NotFound("Hotel not found for X-Booking-Business-ID.")
        return hotel

    @action(detail=False, methods=["get", "put"], url_path="document-code")
    def document_code(self, request):
        hotel = self._hotel_from_business_header(request)
        if request.method == "GET":
            return success({"code": hotel.document_code})
        code = str(request.data.get("code", "")).strip().upper()
        if not re.fullmatch(r"[A-Z]{1,4}", code):
            raise ValidationError({"code": "Use 1 to 4 capital letters (A-Z)."})
        if code != hotel.document_code:
            if Hotel.objects.exclude(pk=hotel.pk).filter(document_code=code).exists():
                raise ValidationError({"code": "This hotel code is already in use."})
            hotel.document_code = code
            hotel.save(update_fields=["document_code"])
        return success({"code": hotel.document_code})

    def _invoice_charges(self, request, field_name):
        hotel = self._hotel_from_business_header(request)
        serializer = InvoiceChargesSerializer(data=(
            getattr(hotel, field_name) if request.method == "GET" else request.data
        ))
        serializer.is_valid(raise_exception=True)
        config = {
            category: [
                {
                    **rule,
                    "value": str(
                        Decimal(rule.get("value", Decimal("0"))).quantize(Decimal("0.01"))
                    ),
                }
                for rule in serializer.validated_data[category]
            ]
            for category in ("taxes", "service_charges")
        }
        if request.method == "GET":
            return success(config)
        charge_model = (
            OTAInvoiceCharge if field_name == "ota_invoice_charges" else PMSInvoiceCharge
        )
        replace_charge_records(hotel, charge_model, config)
        setattr(hotel, field_name, config)
        hotel.save(update_fields=[field_name])
        return success(config)

    @action(detail=False, methods=["get", "put"], url_path="ota-invoice-charges")
    def ota_invoice_charges(self, request):
        return self._invoice_charges(request, "ota_invoice_charges")

    @action(detail=False, methods=["get", "put"], url_path="pms-invoice-charges")
    def pms_invoice_charges(self, request):
        return self._invoice_charges(request, "pms_invoice_charges")


class RoomTypeViewSet(RoomPricingMixin, AdminModelViewSet):
    queryset = RoomType.objects.select_related("hotel")
    serializer_class = RoomTypeSerializer
    filterset_fields = ["hotel", "core_room_type_id", "booking_enabled", "core_active"]
    http_method_names = ["get", "post", "put", "patch", "delete", "head", "options"]
    business_lookup = "hotel__core_business_id"

    def get_queryset(self):
        queryset = super().get_queryset()
        # Core deletions are projected as inactive rows so historical bookings
        # keep valid foreign keys. Hide those archived catalog rows by default,
        # while still allowing an explicit ?core_active=false audit query.
        if "core_active" not in self.request.query_params:
            queryset = queryset.filter(core_active=True)
        ota_enabled = str(self.request.query_params.get("ota_enabled", "all")).strip().lower()
        ota_only = self.request.query_params.get("ota_only")
        if ota_only is not None:
            ota_only = str(ota_only).strip().lower()
            if ota_only not in ["true", "false"]:
                raise ValidationError({"ota_only": "Use true or false."})
            if ota_only == "true":
                ota_enabled = "true"
        ota_sort = str(self.request.query_params.get("ota_sort", "enabled_first")).strip().lower()
        if ota_enabled not in ["all", "true", "false"]:
            raise ValidationError({"ota_enabled": "Use all, true, or false."})
        if ota_sort not in ["enabled_first", "disabled_first"]:
            raise ValidationError({"ota_sort": "Use enabled_first or disabled_first."})

        room_queryset = PhysicalRoom.objects.filter(is_active=True)
        if ota_enabled != "all":
            filter_enabled = ota_enabled == "true"
            room_queryset = room_queryset.filter(ota_enabled=filter_enabled)
            queryset = queryset.filter(
                physical_rooms__is_active=True,
                physical_rooms__ota_enabled=filter_enabled,
            ).distinct()
        ota_order = "-ota_enabled" if ota_sort == "enabled_first" else "ota_enabled"
        room_queryset = room_queryset.annotate(
            active_ota_bookings=Count(
                "assignments",
                filter=Q(
                    assignments__released_at__isnull=True,
                    assignments__booking_room__booking__source=Booking.Source.OTA,
                    assignments__booking_room__booking__status__in=[
                        Booking.Status.PENDING_PAYMENT, Booking.Status.WAITING_PAYMENT,
                        Booking.Status.CONFIRMED,
                        Booking.Status.CHECKED_IN,
                    ],
                    assignments__booking_room__booking__check_out__gt=timezone.localdate(),
                ),
                distinct=True,
            ),
        ).order_by(ota_order, "building", "floor", "room_number", "id")
        return queryset.prefetch_related(
            "meal_plan_links", "meal_plan_links__meal_plan", "price_discounts", "seasonal_rates", "upcoming_rates",
            Prefetch(
                "physical_rooms",
                queryset=room_queryset,
                to_attr="room_type_room_list",
            ),
        )


class MealPlanViewSet(AdminModelViewSet):
    queryset = MealPlan.objects.select_related("hotel")
    serializer_class = AdminMealPlanSerializer
    filterset_fields = [
        "hotel", "core_meal_plan_id", "availability", "core_active",
        "is_default_for_room_type_breakfast", "plan_type",
    ]
    http_method_names = ["get", "head", "options"]
    business_lookup = "hotel__core_business_id"

    def get_queryset(self):
        queryset = super().get_queryset()
        guest_market = self.request.query_params.get("guest_market", RatePlan.GuestMarket.LOCAL)
        if guest_market not in [RatePlan.GuestMarket.LOCAL, RatePlan.GuestMarket.FOREIGN]:
            raise ValidationError({"guest_market": "Use local or foreign."})
        business_id = self.request.query_params.get("business_id")
        if business_id is not None:
            try:
                business_id = int(business_id)
            except (TypeError, ValueError):
                raise ValidationError({"business_id": "Use a positive integer."})
            if business_id < 1:
                raise ValidationError({"business_id": "Use a positive integer."})
            queryset = queryset.filter(hotel__core_business_id=business_id)

        default_breakfast = self.request.query_params.get("is_default_for_room_type_breakfast")
        if default_breakfast is not None:
            default_breakfast = str(default_breakfast).strip().lower()
            if default_breakfast not in {"true", "false"}:
                raise ValidationError({
                    "is_default_for_room_type_breakfast": "Use true or false."
                })
            queryset = queryset.filter(
                is_default_for_room_type_breakfast=default_breakfast == "true"
            )

        package_type = self.request.query_params.get("package_type")
        if package_type is not None:
            package_type = str(package_type).strip().lower()
            if package_type not in MealPlan.PlanType.values:
                raise ValidationError({
                    "package_type": f"Use one of: {', '.join(MealPlan.PlanType.values)}."
                })
            queryset = queryset.filter(plan_type=package_type)
        return queryset


class RoomTypeMealPlanViewSet(AdminModelViewSet):
    queryset = RoomTypeMealPlan.objects.select_related("room_type", "room_type__hotel", "meal_plan")
    serializer_class = RoomTypeMealPlanSerializer
    filterset_fields = ["room_type", "meal_plan", "is_included", "is_default", "is_guest_selectable"]
    http_method_names = ["get", "head", "options"]
    business_lookup = "room_type__hotel__core_business_id"


class PhysicalRoomViewSet(AdminModelViewSet):
    queryset = PhysicalRoom.objects.select_related("hotel", "room_type")
    serializer_class = PhysicalRoomSerializer
    filterset_fields = [
        "hotel", "room_type", "floor", "building", "core_building_id", "core_floor_id", "status", "is_active",
    ]
    http_method_names = ["get", "patch", "head", "options"]
    business_lookup = "hotel__core_business_id"

    def perform_update(self, serializer):
        previous_status = serializer.instance.status
        previous_note = serializer.instance.note
        room = serializer.save()
        if room.status != previous_status:
            from booking.services import ensure_daily_inventory_for_room_type
            ensure_daily_inventory_for_room_type(room.room_type)
            if room.status == PhysicalRoom.Status.OUT_OF_SERVICE:
                action_name = PhysicalRoomActionHistory.Action.OUT_OF_SERVICE_STARTED
            elif previous_status == PhysicalRoom.Status.OUT_OF_SERVICE:
                action_name = PhysicalRoomActionHistory.Action.OUT_OF_SERVICE_ENDED
            elif previous_status == PhysicalRoom.Status.CLEANING and room.status == PhysicalRoom.Status.VACANT:
                action_name = PhysicalRoomActionHistory.Action.CLEANING_COMPLETED
            else:
                action_name = PhysicalRoomActionHistory.Action.STATUS_CHANGED
            _record_room_history(
                room,
                action_name,
                request=self.request,
                old_status=previous_status,
                new_status=room.status,
                note=room.note or previous_note,
            )
        elif room.note != previous_note:
            _record_room_history(
                room,
                PhysicalRoomActionHistory.Action.STATUS_CHANGED,
                request=self.request,
                old_status=room.status,
                new_status=room.status,
                note=room.note,
                metadata={"note_changed": True, "previous_note": previous_note},
            )

    @action(detail=True, methods=["get"], url_path="active-invoices")
    def active_invoices(self, request, pk=None):
        room = self.filter_queryset(self.get_queryset()).filter(
            core_physical_room_id=pk,
        ).first()
        if room is None:
            raise NotFound("Physical room was not found for the supplied core physical room ID.")
        assignments = RoomAssignment.objects.filter(
            physical_room=room,
            released_at__isnull=True,
            booking_room__booking__status__in=[
                Booking.Status.CONFIRMED,
                Booking.Status.CHECKED_IN,
            ],
        ).select_related(
            "booking_room__booking",
        ).prefetch_related(
            "booking_room__booking__guests",
            "booking_room__booking__payments",
            "booking_room__booking__invoices__lines",
            "booking_room__booking__invoices__receipts",
        ).order_by(
            "booking_room__booking__check_in",
            "booking_room__booking__check_out",
            "id",
        )
        records = []
        for assignment in assignments:
            booking = assignment.booking_room.booking
            primary_guest = next(
                (guest for guest in booking.guests.all() if guest.is_primary),
                None,
            )
            contact_name = primary_guest.name if primary_guest else booking.contact_name
            contact_phone = (
                primary_guest.phone if primary_guest and primary_guest.phone
                else booking.contact_phone
            )
            contact_email = (
                primary_guest.email if primary_guest and primary_guest.email
                else booking.contact_email
            )
            records.append({
                "assignment_id": assignment.id,
                "reservation_status": (
                    "occupied"
                    if booking.status == Booking.Status.CHECKED_IN
                    else "reserved"
                ),
                "booking_id": str(booking.id),
                "booking_code": booking.booking_code,
                "booking_reference": booking.reference,
                "booking_status": booking.status,
                **booking.hotel_ota_status_payload,
                "check_in": booking.check_in,
                "check_out": booking.check_out,
                "contact_name": contact_name,
                "contact_phone": contact_phone,
                "contact_email": contact_email,
                "guest": {
                    "name": contact_name,
                    "phone": contact_phone,
                    "email": contact_email,
                },
                "invoice_url": booking_invoice_url(booking),
                "receipt_url": booking_receipt_url(booking),
                "invoices": InvoiceSerializer(
                    booking.invoices.all(), many=True, context={"request": request},
                ).data,
            })
        return success({
            "physical_room": {
                "id": room.id,
                "core_physical_room_id": room.core_physical_room_id,
                "room_number": room.room_number,
                "status": room.status,
            },
            "ordering": "check_in",
            "count": len(records),
            "records": records,
        })

    @action(detail=True, methods=["get"], url_path="history")
    def history(self, request, pk=None):
        room = self.filter_queryset(self.get_queryset()).filter(
            core_physical_room_id=pk,
        ).first()
        if room is None:
            raise NotFound("Physical room was not found for the supplied core physical room ID.")
        queryset = room.action_history.select_related("booking", "block").prefetch_related(
            "booking__payments",
            "booking__invoices",
        )
        include_system_events = str(
            request.query_params.get("include_system_events", "")
        ).strip().lower() in {"1", "true", "yes"}
        if not include_system_events:
            queryset = queryset.exclude(action__in=[
                PhysicalRoomActionHistory.Action.CLEANING_STARTED,
                PhysicalRoomActionHistory.Action.STATUS_CHANGED,
            ])
        date_from = parse_date(request.query_params.get("date_from", ""))
        date_to = parse_date(request.query_params.get("date_to", ""))
        if request.query_params.get("date_from") and not date_from:
            raise ValidationError({"date_from": "Use YYYY-MM-DD format."})
        if request.query_params.get("date_to") and not date_to:
            raise ValidationError({"date_to": "Use YYYY-MM-DD format."})
        if date_from:
            queryset = queryset.filter(created_at__date__gte=date_from)
        if date_to:
            queryset = queryset.filter(created_at__date__lte=date_to)
        if date_from and date_to and date_to < date_from:
            raise ValidationError({"date_to": "Must be on or after date_from."})
        return success(PhysicalRoomActionHistorySerializer(queryset, many=True).data)

    def retrieve(self, request, *args, **kwargs):
        room = self.get_object()
        query = RoomBoardQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        requested_business_id = query.validated_data.get("core_business_id")
        if requested_business_id and requested_business_id != room.hotel.core_business_id:
            raise ValidationError("core_business_id does not match this room's business.")
        target_date = query.validated_data.get("date") or timezone.localdate()
        board = RoomBoardView()
        row = board.build_board(room.hotel, target_date, {}, room_id=room.pk)["rooms"][0]
        current_booking = row["current_booking"]
        if current_booking is not None:
            invoices = Invoice.objects.filter(booking_id=row["booking_id"]).select_related(
                "booking__hotel",
            ).prefetch_related("lines", "receipts")
            current_booking["invoices"] = InvoiceSerializer(
                invoices, many=True, context={"request": request},
            ).data
        if current_booking is not None and current_booking.get("source") != Booking.Source.HOURLY:
            from booking.pms_charges import payment_section
            booking = Booking.objects.get(pk=row["booking_id"])
            current_booking["payment_section"] = payment_section(booking, request)
        data = PhysicalRoomSerializer(room, context={"request": request}).data
        data.update(row)
        data["date"] = target_date
        return success(data)


class PhysicalRoomBlockViewSet(AdminModelViewSet):
    queryset = PhysicalRoomBlock.objects.select_related("physical_room", "physical_room__hotel", "physical_room__room_type")
    serializer_class = PhysicalRoomBlockSerializer
    filterset_fields = ["physical_room", "start_date", "end_date", "is_active"]
    business_lookup = "physical_room__hotel__core_business_id"

    def _reconcile_inventory(self, room):
        from booking.services import ensure_daily_inventory_for_room_type
        ensure_daily_inventory_for_room_type(room.room_type)

    def perform_create(self, serializer):
        block = serializer.save()
        _record_room_history(
            block.physical_room,
            PhysicalRoomActionHistory.Action.BLOCK_CREATED,
            request=self.request,
            block=block,
            note=block.note,
            metadata={"start_date": str(block.start_date), "end_date": str(block.end_date)},
        )
        self._reconcile_inventory(block.physical_room)

    def perform_update(self, serializer):
        old_room = serializer.instance.physical_room
        block = serializer.save()
        _record_room_history(
            block.physical_room,
            PhysicalRoomActionHistory.Action.BLOCK_UPDATED,
            request=self.request,
            block=block,
            note=block.note,
            metadata={"start_date": str(block.start_date), "end_date": str(block.end_date)},
        )
        self._reconcile_inventory(old_room)
        if block.physical_room_id != old_room.id:
            self._reconcile_inventory(block.physical_room)

    def perform_destroy(self, instance):
        room = instance.physical_room
        from booking.pms_room_access import require_pms_room
        require_pms_room(room)
        _record_room_history(
            room,
            PhysicalRoomActionHistory.Action.UNBLOCKED,
            request=self.request,
            block=instance,
            note=instance.note,
            metadata={"start_date": str(instance.start_date), "end_date": str(instance.end_date), "deleted": True},
        )
        instance.delete()
        self._reconcile_inventory(room)

    @action(detail=True, methods=["post"], url_path="unblock")
    @transaction.atomic
    def unblock(self, request, pk=None):
        block = PhysicalRoomBlock.objects.select_for_update().select_related(
            "physical_room",
            "physical_room__hotel",
            "physical_room__room_type",
        ).get(pk=self.get_object().pk)
        from booking.pms_room_access import require_pms_room
        require_pms_room(block.physical_room)
        if block.is_active:
            block.is_active = False
            block.save(update_fields=["is_active", "updated_at"])
            _record_room_history(
                block.physical_room,
                PhysicalRoomActionHistory.Action.UNBLOCKED,
                request=request,
                block=block,
                note=block.note,
                metadata={"start_date": str(block.start_date), "end_date": str(block.end_date)},
            )
            self._reconcile_inventory(block.physical_room)
        return success(PhysicalRoomBlockSerializer(block, context={"request": request}).data)


class RatePlanViewSet(AdminModelViewSet):
    queryset = RatePlan.objects.select_related("room_type", "room_type__hotel")
    serializer_class = RatePlanSerializer
    filterset_fields = ["room_type", "guest_market", "source", "is_default", "is_active"]
    business_lookup = "room_type__hotel__core_business_id"

    def perform_destroy(self, instance):
        if instance.source == RatePlan.Source.CORE:
            raise ValidationError("Core-generated default RatePlans cannot be deleted.")
        instance.is_active = False
        instance.save(update_fields=["is_active"])


class DailyInventoryViewSet(AdminModelViewSet):
    queryset = DailyInventory.objects.select_related("room_type", "room_type__hotel")
    serializer_class = DailyInventorySerializer
    filterset_fields = ["room_type", "stay_date", "stop_sell"]
    business_lookup = "room_type__hotel__core_business_id"

    @action(detail=False, methods=["post"], url_path="bulk-upsert")
    @transaction.atomic
    def bulk_upsert(self, request):
        serializer = DailyInventoryBulkUpsertSerializer(data=request.data, context={"request": request})
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        current_date = data["start_date"]
        created_count = 0
        updated_count = 0
        row_ids = []
        while current_date <= data["end_date"]:
            row, created = DailyInventory.objects.select_for_update().get_or_create(
                room_type=data["room_type"],
                stay_date=current_date,
                defaults={"total_rooms": data["total_rooms"], "stop_sell": data["stop_sell"]},
            )
            if not created:
                committed = row.held_rooms + row.reserved_rooms
                if data["total_rooms"] < committed:
                    raise ValidationError({
                        "total_rooms": f"Cannot set {current_date} below {committed} held/reserved rooms."
                    })
                row.total_rooms = data["total_rooms"]
                row.stop_sell = data["stop_sell"]
                row.save(update_fields=["total_rooms", "stop_sell"])
            row_ids.append(row.id)
            created_count += int(created)
            updated_count += int(not created)
            current_date += timedelta(days=1)
        rows = DailyInventory.objects.filter(id__in=row_ids).order_by("stay_date")
        return success({
            "room_type_id": data["room_type"].id,
            "start_date": data["start_date"],
            "end_date": data["end_date"],
            "created": created_count,
            "updated": updated_count,
            "inventory": DailyInventorySerializer(rows, many=True).data,
        })


class DailyRateViewSet(AdminModelViewSet):
    queryset = DailyRate.objects.select_related("rate_plan", "rate_plan__room_type")
    serializer_class = DailyRateSerializer
    filterset_fields = ["rate_plan", "stay_date"]
    business_lookup = "rate_plan__room_type__hotel__core_business_id"

    @action(detail=False, methods=["post"], url_path="bulk-upsert")
    @transaction.atomic
    def bulk_upsert(self, request):
        serializer = DailyRateBulkUpsertSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        current_date = data["start_date"]
        created_count = 0
        updated_count = 0
        rate_ids = []
        defaults = {
            "base_price": data["base_price"],
            "usd_display_price": data.get("usd_display_price"),
            "price": data["price"],
            "min_stay": data["min_stay"],
            "closed_to_arrival": data["closed_to_arrival"],
            "closed_to_departure": data["closed_to_departure"],
        }
        while current_date <= data["end_date"]:
            daily_rate, created = DailyRate.objects.update_or_create(
                rate_plan=data["rate_plan"],
                stay_date=current_date,
                defaults=defaults,
            )
            rate_ids.append(daily_rate.id)
            created_count += int(created)
            updated_count += int(not created)
            current_date += timedelta(days=1)

        rates = DailyRate.objects.filter(id__in=rate_ids).order_by("stay_date")
        return success({
            "rate_plan_id": data["rate_plan"].id,
            "start_date": data["start_date"],
            "end_date": data["end_date"],
            "created": created_count,
            "updated": updated_count,
            "rates": DailyRateSerializer(rates, many=True).data,
        })


class RatePeriodViewSet(AdminModelViewSet):
    queryset = RatePeriod.objects.select_related("rate_plan", "rate_plan__room_type", "rate_plan__room_type__hotel")
    serializer_class = RatePeriodSerializer
    filterset_fields = ["rate_plan", "start_date", "end_date", "is_active"]
    business_lookup = "rate_plan__room_type__hotel__core_business_id"

    @transaction.atomic
    def create(self, request, *args, **kwargs):
        rate_plan_id = request.data.get("rate_plan")
        if rate_plan_id:
            RatePlan.objects.select_for_update().filter(id=rate_plan_id).exists()
        return super().create(request, *args, **kwargs)

    @transaction.atomic
    def update(self, request, *args, **kwargs):
        instance = self.get_object()
        rate_plan_id = request.data.get("rate_plan", instance.rate_plan_id)
        RatePlan.objects.select_for_update().filter(id=rate_plan_id).exists()
        return super().update(request, *args, **kwargs)


class AddOnViewSet(AdminModelViewSet):
    queryset = AddOn.objects.select_related("hotel", "template")
    serializer_class = AddOnSerializer
    filterset_fields = ["hotel", "service_type", "template", "pricing_unit", "currency", "is_active"]
    business_lookup = "hotel__core_business_id"


def _core_user_id(request):
    if request.user and request.user.is_authenticated:
        return getattr(request.user, "id", None)
    try:
        value = int(request.headers.get("X-Core-User-ID", ""))
        return value if value > 0 else None
    except (TypeError, ValueError):
        return None


class AddOnTemplateRequestViewSet(BusinessScopedQuerysetMixin, FormattedResponseMixin, mixins.CreateModelMixin, mixins.ListModelMixin, mixins.RetrieveModelMixin, viewsets.GenericViewSet):
    permission_classes = [HasBookingAdminKey]
    serializer_class = AddOnTemplateRequestSerializer
    queryset = AddOnTemplateRequest.objects.select_related("hotel", "approved_template")
    filterset_fields = ["status"]
    business_scoped = True
    business_lookup = "hotel__core_business_id"

    def perform_create(self, serializer):
        core_business_id = getattr(self.request, "booking_core_business_id", None)
        hotel = Hotel.objects.filter(core_business_id=core_business_id, is_active=True).first()
        if not hotel:
            raise NotFound("The subscribed hotel is not synced in the booking engine.")
        serializer.save(hotel=hotel, requested_by_core_user_id=_core_user_id(self.request))


class SuperAdminAddOnTemplateViewSet(FormattedResponseMixin, viewsets.ModelViewSet):
    authentication_classes = [CoreJWTAuthentication]
    permission_classes = [IsCoreSuperAdmin]
    serializer_class = AddOnTemplateSerializer
    queryset = AddOnTemplate.objects.all()
    filterset_fields = ["code", "status", "version"]
    http_method_names = ["get", "post", "patch", "head", "options"]

    @transaction.atomic
    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        code = serializer.validated_data["code"]
        AddOnTemplate.objects.select_for_update().filter(code=code).exists()
        version = (AddOnTemplate.objects.filter(code=code).aggregate(value=Max("version"))["value"] or 0) + 1
        template = serializer.save(
            version=version,
            status=AddOnTemplate.Status.DRAFT,
            created_by_core_user_id=_core_user_id(request),
        )
        return success(
            self.get_serializer(template).data,
            status_code=status.HTTP_201_CREATED,
            status=status.HTTP_201_CREATED,
        )

    def update(self, request, *args, **kwargs):
        if self.get_object().status != AddOnTemplate.Status.DRAFT:
            raise ValidationError("Only a draft template version can be edited.")
        return super().update(request, *args, **kwargs)

    @action(detail=True, methods=["post"])
    @transaction.atomic
    def publish(self, request, pk=None):
        template = AddOnTemplate.objects.select_for_update().get(pk=self.get_object().pk)
        if template.status == AddOnTemplate.Status.ARCHIVED:
            raise ValidationError("An archived template cannot be published.")
        AddOnTemplate.objects.filter(
            code=template.code,
            status=AddOnTemplate.Status.PUBLISHED,
        ).exclude(pk=template.pk).update(status=AddOnTemplate.Status.ARCHIVED)
        template.status = AddOnTemplate.Status.PUBLISHED
        template.published_at = timezone.now()
        template.save(update_fields=["status", "published_at", "updated_at"])
        return success(self.get_serializer(template).data)

    @action(detail=True, methods=["post"])
    def archive(self, request, pk=None):
        template = self.get_object()
        template.status = AddOnTemplate.Status.ARCHIVED
        template.save(update_fields=["status", "updated_at"])
        return success(self.get_serializer(template).data)

    @action(detail=True, methods=["post"], url_path="new-version")
    @transaction.atomic
    def new_version(self, request, pk=None):
        source = AddOnTemplate.objects.select_for_update().get(pk=self.get_object().pk)
        version = (AddOnTemplate.objects.filter(code=source.code).aggregate(value=Max("version"))["value"] or 0) + 1
        template = AddOnTemplate.objects.create(
            code=source.code,
            version=version,
            name=source.name,
            description=source.description,
            allowed_pricing_units=source.allowed_pricing_units,
            configuration_schema=source.configuration_schema,
            status=AddOnTemplate.Status.DRAFT,
            created_by_core_user_id=_core_user_id(request),
        )
        return success(
            self.get_serializer(template).data,
            status_code=status.HTTP_201_CREATED,
            status=status.HTTP_201_CREATED,
        )


class SuperAdminAddOnTemplateRequestViewSet(FormattedResponseMixin, mixins.ListModelMixin, mixins.RetrieveModelMixin, viewsets.GenericViewSet):
    authentication_classes = [CoreJWTAuthentication]
    permission_classes = [IsCoreSuperAdmin]
    serializer_class = AddOnTemplateRequestSerializer
    queryset = AddOnTemplateRequest.objects.select_related("hotel", "approved_template")
    filterset_fields = ["status", "hotel"]

    @action(detail=True, methods=["post"])
    def reviewing(self, request, pk=None):
        template_request = self.get_object()
        if template_request.status != AddOnTemplateRequest.Status.PENDING:
            raise ValidationError("Only a pending request can move to reviewing.")
        template_request.status = AddOnTemplateRequest.Status.REVIEWING
        template_request.reviewed_by_core_user_id = _core_user_id(request)
        template_request.save(update_fields=["status", "reviewed_by_core_user_id", "updated_at"])
        return success(self.get_serializer(template_request).data)

    @action(detail=True, methods=["post"])
    @transaction.atomic
    def approve(self, request, pk=None):
        template_request = AddOnTemplateRequest.objects.select_for_update().select_related("hotel").get(pk=self.get_object().pk)
        if template_request.status not in [AddOnTemplateRequest.Status.PENDING, AddOnTemplateRequest.Status.REVIEWING]:
            raise ValidationError("Only a pending or reviewing request can be approved.")
        approval = AddOnTemplateApprovalSerializer(data=request.data)
        approval.is_valid(raise_exception=True)
        data = approval.validated_data
        code = data["code"] or slugify(template_request.requested_name)
        allowed_pricing_units = data.get("allowed_pricing_units") or template_request.suggested_pricing_units or [AddOn.PricingUnit.PER_BOOKING]
        configuration_schema = data.get("configuration_schema") or template_request.suggested_schema or {"version": 1, "fields": []}
        template_serializer = AddOnTemplateSerializer(data={
            "code": code,
            "name": data.get("name", template_request.requested_name),
            "description": data.get("description", template_request.description),
            "allowed_pricing_units": allowed_pricing_units,
            "configuration_schema": configuration_schema,
        })
        template_serializer.is_valid(raise_exception=True)
        AddOnTemplate.objects.select_for_update().filter(code=code).exists()
        version = (AddOnTemplate.objects.filter(code=code).aggregate(value=Max("version"))["value"] or 0) + 1
        AddOnTemplate.objects.filter(code=code, status=AddOnTemplate.Status.PUBLISHED).update(status=AddOnTemplate.Status.ARCHIVED)
        template = template_serializer.save(
            version=version,
            status=AddOnTemplate.Status.PUBLISHED,
            created_by_core_user_id=_core_user_id(request),
            published_at=timezone.now(),
        )
        template_request.status = AddOnTemplateRequest.Status.APPROVED
        template_request.reviewed_by_core_user_id = _core_user_id(request)
        template_request.reviewed_at = timezone.now()
        template_request.admin_note = data.get("admin_note", "")
        template_request.approved_template = template
        template_request.save(update_fields=[
            "status", "reviewed_by_core_user_id", "reviewed_at", "admin_note", "approved_template", "updated_at",
        ])
        return success(self.get_serializer(template_request).data)

    @action(detail=True, methods=["post"])
    def reject(self, request, pk=None):
        template_request = self.get_object()
        if template_request.status not in [AddOnTemplateRequest.Status.PENDING, AddOnTemplateRequest.Status.REVIEWING]:
            raise ValidationError("Only a pending or reviewing request can be rejected.")
        rejection = AddOnTemplateRejectionSerializer(data=request.data)
        rejection.is_valid(raise_exception=True)
        template_request.status = AddOnTemplateRequest.Status.REJECTED
        template_request.reviewed_by_core_user_id = _core_user_id(request)
        template_request.reviewed_at = timezone.now()
        template_request.admin_note = rejection.validated_data["admin_note"]
        template_request.save(update_fields=[
            "status", "reviewed_by_core_user_id", "reviewed_at", "admin_note", "updated_at",
        ])
        return success(self.get_serializer(template_request).data)


def _positive_query_int(request, name, default, maximum=None):
    try:
        value = int(request.query_params.get(name, default))
    except (TypeError, ValueError):
        raise ValidationError({name: "Must be a positive integer."})
    if value < 1 or (maximum is not None and value > maximum):
        message = f"Must be between 1 and {maximum}." if maximum else "Must be a positive integer."
        raise ValidationError({name: message})
    return value


def _page_payload(items, offset, limit, total_count):
    total_pages = (total_count + limit - 1) // limit if total_count else 0
    return {
        "offset": offset,
        "limit": limit,
        "total_count": total_count,
        "total_pages": total_pages,
        "has_previous": offset > 1,
        "has_next": offset < total_pages,
        "results": items,
    }


def _snapshot_location(hotel):
    snapshot = hotel.core_snapshot or {}
    branches = snapshot.get("branches") or []
    branches = [branch for branch in branches if isinstance(branch, dict)]
    main_branch = next((branch for branch in branches if branch.get("is_main") is True), None)
    branch = main_branch or (branches[0] if branches else {})

    def pick(*names):
        # Older provisioning payloads exposed location at the business level,
        # while current Core payloads expose it on the main business branch.
        # Keep the former as the first choice for backwards compatibility.
        for source in (snapshot, branch):
            for name in names:
                value = source.get(name)
                if value not in (None, ""):
                    if isinstance(value, dict):
                        return {
                            "id": value.get("id"),
                            "name": value.get("name") or value.get("title"),
                        }
                    return value
        return None

    return {
        "state": pick("state", "state_region", "state_name", "state_id"),
        "city": pick("city", "city_name", "city_id"),
        "township": pick("township", "tsp", "township_name", "tsp_name", "township_id", "tsp_id"),
    }


def _hotel_merchant_contact(hotel):
    """Return Merchant Verification contact fields from the Core projection."""
    snapshot = hotel.core_snapshot or {}
    verification = (
        snapshot.get("merchant_verification")
        or snapshot.get("business_verification")
        or snapshot.get("verification")
        or {}
    )
    if not isinstance(verification, dict):
        verification = {}
    return {
        "phone": (
            verification.get("business_contact_phone_number")
            or snapshot.get("business_contact_phone_number")
            or snapshot.get("phone")
            or snapshot.get("phone_no")
            or hotel.phone
            or ""
        ),
        "email": (
            verification.get("business_contact_email")
            or snapshot.get("business_contact_email")
            or snapshot.get("email")
            or snapshot.get("business_email")
            or ""
        ),
        "address": (
            verification.get("hotel_address")
            or snapshot.get("hotel_address")
            or snapshot.get("address")
            or snapshot.get("address_info")
            or hotel.address
            or ""
        ),
    }


def _hotel_matches_location(hotel, field, expected):
    if not expected:
        return True
    value = _snapshot_location(hotel).get(field)
    if isinstance(value, dict):
        candidates = [value.get("id"), value.get("name")]
    else:
        candidates = [value]
    expected = str(expected).strip().lower()
    return any(str(candidate).strip().lower() == expected for candidate in candidates if candidate is not None)


SUPERADMIN_HIDDEN_TEST_CITY_ID = 999999
SUPERADMIN_VISIBLE_OTA_BOOKING_STATUSES = [
    Booking.Status.CONFIRMED,
    Booking.Status.CHECKED_IN,
    Booking.Status.CHECKED_OUT,
]


def _follow_up_payload(booking):
    try:
        follow_up = booking.ota_follow_up
    except OTABookingFollowUp.DoesNotExist:
        follow_up = None
    if not follow_up:
        return {
            "status": OTABookingFollowUp.Status.PENDING,
            "status_display": OTABookingFollowUp.Status.PENDING.label,
            "note": "",
            "contact_channel": "",
            "informed_at": None,
            "informed_by_core_user_id": None,
            "updated_at": None,
        }
    return {
        "status": follow_up.status,
        "status_display": follow_up.get_status_display(),
        "note": follow_up.note,
        "contact_channel": follow_up.contact_channel,
        "informed_at": follow_up.informed_at,
        "informed_by_core_user_id": follow_up.informed_by_core_user_id,
        "updated_at": follow_up.updated_at,
    }


def _ota_booking_payload(booking):
    hotel = booking.hotel
    try:
        hotel_tz = ZoneInfo(hotel.timezone or settings.TIME_ZONE)
    except ZoneInfoNotFoundError:
        hotel_tz = timezone.get_current_timezone()
    created_at = timezone.localtime(booking.created_at, hotel_tz)
    room_lines = []
    adults = children = room_quantity = 0
    for room in booking.rooms.all():
        snapshot = room.room_type_snapshot or {}
        room_lines.append({
            "room_type_id": room.room_type_id,
            "room_type_name": snapshot.get("name") or room.room_type.name,
            "quantity": room.quantity,
            "adults": room.adults,
            "children": room.children,
        })
        room_quantity += room.quantity
        adults += room.adults
        children += room.children
    merchant_contact = _hotel_merchant_contact(hotel)
    return {
        "id": booking.id,
        "reference": booking.reference,
        "booking_code": booking.booking_code,
        "status": booking.status,
        "source": booking.source,
        "is_no_show": booking.is_no_show,
        **booking.hotel_ota_status_payload,
        "created_at": created_at,
        "created_date": created_at.date(),
        "created_time": created_at.strftime("%H:%M"),
        "hotel": {
            "id": hotel.id,
            "core_business_id": hotel.core_business_id,
            "name": hotel.name,
            "phone": merchant_contact["phone"],
            "email": merchant_contact["email"],
            "address": merchant_contact["address"],
            "package": hotel.package,
            "location": _snapshot_location(hotel),
        },
        "guest": {
            "name": booking.contact_name,
            "phone": booking.contact_phone,
            "email": booking.contact_email,
            "adults": adults,
            "children": children,
            "total_guests": adults + children,
        },
        "stay": {
            "check_in": booking.check_in,
            "check_out": booking.check_out,
            "nights": booking.nights,
            "room_quantity": room_quantity,
            "rooms": room_lines,
        },
        "currency": booking.currency,
        "amount": booking.price_before_coupon,
        "amount_paid": booking.amount_paid,
        "amount_due": max(booking.grand_total - booking.amount_paid, Decimal("0")),
        "follow_up": _follow_up_payload(booking),
    }


def _filter_superadmin_hotels(request):
    hotels = list(Hotel.objects.filter(is_active=True))
    hotel_value = request.query_params.get("hotel_id") or request.query_params.get("core_business_id")
    search = (request.query_params.get("search") or request.query_params.get("hotel") or "").strip().lower()
    requested_city = request.query_params.get("city_id") or request.query_params.get("city")
    if str(requested_city or "").strip() != str(SUPERADMIN_HIDDEN_TEST_CITY_ID):
        hotels = [
            hotel for hotel in hotels
            if not _hotel_matches_location(hotel, "city", SUPERADMIN_HIDDEN_TEST_CITY_ID)
        ]
    if hotel_value:
        hotels = [hotel for hotel in hotels if str(hotel.id) == str(hotel_value) or str(hotel.core_business_id) == str(hotel_value)]
    if search:
        hotels = [hotel for hotel in hotels if search in hotel.name.lower()]
    for field in ("state", "city", "township"):
        expected = request.query_params.get(f"{field}_id") or request.query_params.get(field)
        hotels = [hotel for hotel in hotels if _hotel_matches_location(hotel, field, expected)]
    return hotels


def _date_param(request, name, default=None):
    raw = request.query_params.get(name)
    if not raw:
        return default
    value = parse_date(raw)
    if value is None:
        raise ValidationError({name: "Use YYYY-MM-DD format."})
    return value


class SuperAdminOTABookingListView(APIView):
    authentication_classes = [CoreJWTAuthentication]
    permission_classes = [IsCoreRemittanceFinance]
    finance_read_only = True

    def get(self, request):
        offset = _positive_query_int(request, "offset", 1)
        limit = _positive_query_int(request, "limit", 20, maximum=200)
        hotels = _filter_superadmin_hotels(request)
        queryset = Booking.objects.filter(
            source=Booking.Source.OTA,
            status__in=SUPERADMIN_VISIBLE_OTA_BOOKING_STATUSES,
            hotel_id__in=[hotel.id for hotel in hotels],
        ).select_related("hotel", "ota_follow_up").prefetch_related("rooms__room_type")
        date_from = _date_param(request, "date_from")
        date_to = _date_param(request, "date_to")
        date_filter = request.query_params.get("date_filter", "all").strip().lower().replace(" ", "_")
        date_filter = {"thisweek": "this_week", "thismonth": "this_month"}.get(date_filter, date_filter)
        today = timezone.localdate()
        preset_from = preset_to = None
        if date_filter == "today":
            preset_from = preset_to = today
        elif date_filter == "this_week":
            preset_from = today - timedelta(days=today.weekday())
            preset_to = preset_from + timedelta(days=6)
        elif date_filter == "this_month":
            preset_from = today.replace(day=1)
            preset_to = (preset_from + timedelta(days=32)).replace(day=1) - timedelta(days=1)
        elif date_filter != "all":
            raise ValidationError({"date_filter": "Use all, today, this_week, or this_month."})
        if preset_from:
            date_from = max(date_from, preset_from) if date_from else preset_from
            date_to = min(date_to, preset_to) if date_to else preset_to
        if date_from and date_to and date_from > date_to:
            raise ValidationError({"date_to": "Must be on or after date_from within the selected date filter."})
        if date_from:
            queryset = queryset.filter(created_at__date__gte=date_from)
        if date_to:
            queryset = queryset.filter(created_at__date__lte=date_to)
        booking_status = request.query_params.get("booking_status")
        if booking_status:
            queryset = queryset.filter(status=booking_status)
        follow_up_status = request.query_params.get("follow_up_status")
        if follow_up_status == OTABookingFollowUp.Status.PENDING:
            queryset = queryset.filter(Q(ota_follow_up__isnull=True) | Q(ota_follow_up__status=follow_up_status))
        elif follow_up_status:
            queryset = queryset.filter(ota_follow_up__status=follow_up_status)
        queryset = queryset.order_by("-created_at", "-id")
        total_count = queryset.count()

        daily_totals = defaultdict(lambda: {"count": 0, "amounts": defaultdict(Decimal)})
        for created_at, currency, amount in queryset.values_list("created_at", "currency", "grand_total"):
            day = timezone.localtime(created_at).date().isoformat()
            daily_totals[day]["count"] += 1
            daily_totals[day]["amounts"][currency] += amount

        start = (offset - 1) * limit
        page_bookings = list(queryset[start:start + limit])
        groups = []
        group_map = {}
        today = timezone.localdate()
        for booking in page_bookings:
            payload = _ota_booking_payload(booking)
            day = payload["created_date"].isoformat()
            if day not in group_map:
                stats = daily_totals[day]
                group = {
                    "date": day,
                    "label": "Today" if payload["created_date"] == today else day,
                    "count": stats["count"],
                    "amounts_by_currency": dict(stats["amounts"]),
                    "currency": next(iter(stats["amounts"])) if len(stats["amounts"]) == 1 else None,
                    "total_amount": next(iter(stats["amounts"].values())) if len(stats["amounts"]) == 1 else None,
                    "bookings": [],
                }
                group_map[day] = group
                groups.append(group)
            group_map[day]["bookings"].append(payload)
        payload = _page_payload(groups, offset, limit, total_count)
        payload.update(date_filter=date_filter, date_from=date_from, date_to=date_to)
        return success(payload)


class SuperAdminOTABookingDetailView(APIView):
    authentication_classes = [CoreJWTAuthentication]
    permission_classes = [IsCoreRemittanceFinance]
    finance_read_only = True

    def get(self, request, booking_id):
        booking = (
            Booking.objects.filter(id=booking_id, source=Booking.Source.OTA)
            .select_related("hotel", "ota_follow_up")
            .prefetch_related("rooms__room_type")
            .first()
        )
        if not booking:
            raise NotFound("OTA booking not found.")
        return success(_ota_booking_payload(booking))


class SuperAdminOTABookingFollowUpView(APIView):
    authentication_classes = [CoreJWTAuthentication]
    permission_classes = [IsCoreRemittanceFinance]
    finance_read_only = True

    def get(self, request, booking_id):
        booking = Booking.objects.filter(
            id=booking_id, source=Booking.Source.OTA,
        ).select_related("ota_follow_up").first()
        if not booking:
            raise NotFound("OTA booking not found.")
        return success({"booking_id": booking.id, "follow_up": _follow_up_payload(booking)})

    def patch(self, request, booking_id):
        booking = Booking.objects.filter(id=booking_id, source=Booking.Source.OTA).first()
        if not booking:
            raise NotFound("OTA booking not found.")
        allowed_statuses = {choice for choice, _ in OTABookingFollowUp.Status.choices}
        allowed_channels = {choice for choice, _ in OTABookingFollowUp.ContactChannel.choices}
        follow_up_status = request.data.get("status", OTABookingFollowUp.Status.PENDING)
        channel = request.data.get("contact_channel", "")
        if follow_up_status not in allowed_statuses:
            raise ValidationError({"status": "Invalid follow-up status."})
        if channel and channel not in allowed_channels:
            raise ValidationError({"contact_channel": "Invalid contact channel."})
        core_user_id = _core_user_id(request)
        existing = OTABookingFollowUp.objects.filter(booking=booking).first()
        defaults = {
            "status": follow_up_status,
            "note": request.data.get("note", ""),
            "contact_channel": channel,
            "updated_by_core_user_id": core_user_id,
        }
        if follow_up_status == OTABookingFollowUp.Status.INFORMED:
            defaults.update(
                informed_at=(existing.informed_at if existing and existing.informed_at else timezone.now()),
                informed_by_core_user_id=(
                    existing.informed_by_core_user_id
                    if existing and existing.informed_by_core_user_id
                    else core_user_id
                ),
            )
        else:
            defaults.update(informed_at=None, informed_by_core_user_id=None)
        OTABookingFollowUp.objects.update_or_create(booking=booking, defaults=defaults)
        booking = Booking.objects.select_related("hotel", "ota_follow_up").prefetch_related("rooms__room_type").get(id=booking.id)
        return success(_ota_booking_payload(booking))


class SuperAdminOTABookingNoShowView(APIView):
    authentication_classes = [CoreJWTAuthentication]
    permission_classes = [IsCoreSuperAdmin]

    def patch(self, request, booking_id):
        booking = Booking.objects.filter(
            id=booking_id,
            source=Booking.Source.OTA,
            hotel__package__in=[Hotel.Package.OTA, Hotel.Package.OTA_PMS],
        ).select_related("hotel", "ota_follow_up").prefetch_related("rooms__room_type").first()
        if not booking:
            raise NotFound("OTA booking not found.")

        is_no_show = request.data.get("is_no_show")
        if not isinstance(is_no_show, bool):
            raise ValidationError({"is_no_show": "Must be a boolean."})

        Booking.objects.filter(pk=booking.pk).update(is_no_show=is_no_show)
        booking.is_no_show = is_no_show
        return success(_ota_booking_payload(booking))


class SuperAdminOTABookingDashboardView(APIView):
    authentication_classes = [CoreJWTAuthentication]
    permission_classes = [IsCoreRemittanceFinance]
    finance_read_only = True

    def get(self, request):
        offset = _positive_query_int(request, "offset", 1)
        limit = _positive_query_int(request, "limit", 20, maximum=200)
        today = timezone.localdate()
        date_to = _date_param(request, "date_to", today)
        date_from = _date_param(request, "date_from", date_to - timedelta(days=6))
        if date_from > date_to:
            raise ValidationError({"date_from": "Must not be after date_to."})
        hotels = [hotel for hotel in _filter_superadmin_hotels(request) if hotel.package in {Hotel.Package.OTA, Hotel.Package.OTA_PMS}]
        summary_hotels = list(hotels)
        quick_filter = request.query_params.get("filter") or request.query_params.get("quick_filter")
        if quick_filter == "ota_only":
            hotels = [hotel for hotel in hotels if hotel.package == Hotel.Package.OTA]
        elif quick_filter == "ota_pms":
            hotels = [hotel for hotel in hotels if hotel.package == Hotel.Package.OTA_PMS]

        hotel_ids = [hotel.id for hotel in summary_hotels]
        all_bookings = list(Booking.objects.filter(
            source=Booking.Source.OTA,
            status__in=SUPERADMIN_VISIBLE_OTA_BOOKING_STATUSES,
            hotel_id__in=hotel_ids,
        ).only("hotel_id", "created_at", "currency", "grand_total"))
        daily = defaultdict(lambda: {"count": 0, "amounts": defaultdict(Decimal)})
        period = defaultdict(lambda: {"count": 0, "amounts": defaultdict(Decimal)})
        lifetime = defaultdict(lambda: {"count": 0, "amounts": defaultdict(Decimal)})
        latest_date = {}
        for booking in all_bookings:
            day = timezone.localtime(booking.created_at).date()
            lifetime[booking.hotel_id]["count"] += 1
            lifetime[booking.hotel_id]["amounts"][booking.currency] += booking.price_before_coupon
            latest_date[booking.hotel_id] = max(latest_date.get(booking.hotel_id, day), day)
            if date_from <= day <= date_to:
                daily[(booking.hotel_id, day)]["count"] += 1
                daily[(booking.hotel_id, day)]["amounts"][booking.currency] += booking.price_before_coupon
                period[booking.hotel_id]["count"] += 1
                period[booking.hotel_id]["amounts"][booking.currency] += booking.price_before_coupon

        inactive_days = _positive_query_int(request, "inactive_days", 60)
        inactive_cutoff = today - timedelta(days=inactive_days)
        refunded_hotel_ids = set(Payment.objects.filter(
            booking__source=Booking.Source.OTA,
            booking__status__in=SUPERADMIN_VISIBLE_OTA_BOOKING_STATUSES,
            booking__hotel_id__in=hotel_ids,
            refunded_amount__gt=0,
        ).values_list("booking__hotel_id", flat=True))
        if quick_filter == "today":
            hotels = [hotel for hotel in hotels if daily[(hotel.id, today)]["count"]]
        elif quick_filter == "last_7_days":
            hotels = [hotel for hotel in hotels if period[hotel.id]["count"]]
        elif quick_filter == "inactive":
            hotels = [hotel for hotel in hotels if latest_date.get(hotel.id) is None or latest_date[hotel.id] < inactive_cutoff]
        elif quick_filter == "refund":
            hotels = [hotel for hotel in hotels if hotel.id in refunded_hotel_ids]

        ordering = request.query_params.get("ordering", "hotel_asc")
        if ordering in {"hotel_desc", "z_to_a"}:
            hotels.sort(key=lambda hotel: hotel.name.lower(), reverse=True)
        elif ordering in {"today_max", "most_today"}:
            hotels.sort(key=lambda hotel: (-daily[(hotel.id, today)]["count"], hotel.name.lower()))
        elif ordering in {"weekly_max", "period_max", "most_last_7_days"}:
            hotels.sort(key=lambda hotel: (-period[hotel.id]["count"], hotel.name.lower()))
        elif ordering in {"total_max", "most_total"}:
            hotels.sort(key=lambda hotel: (-lifetime[hotel.id]["count"], hotel.name.lower()))
        else:
            hotels.sort(key=lambda hotel: hotel.name.lower())

        total_count = len(hotels)
        start = (offset - 1) * limit
        page_hotels = hotels[start:start + limit]
        page_ids = [hotel.id for hotel in page_hotels]
        pending_counts = dict(
            Booking.objects.filter(
                source=Booking.Source.OTA,
                status__in=SUPERADMIN_VISIBLE_OTA_BOOKING_STATUSES,
                hotel_id__in=page_ids,
            )
            .filter(Q(ota_follow_up__isnull=True) | Q(ota_follow_up__status=OTABookingFollowUp.Status.PENDING))
            .values("hotel_id").annotate(total=Count("id")).values_list("hotel_id", "total")
        )
        refund_counts = dict(
            Payment.objects.filter(
                booking__source=Booking.Source.OTA,
                booking__status__in=SUPERADMIN_VISIBLE_OTA_BOOKING_STATUSES,
                booking__hotel_id__in=page_ids,
                refunded_amount__gt=0,
            )
            .values("booking__hotel_id").annotate(total=Count("id")).values_list("booking__hotel_id", "total")
        )
        remittances = {}
        for remittance in OTARemittance.objects.filter(hotel_id__in=page_ids, period_from__lte=date_to, period_to__gte=date_from).order_by("hotel_id", "-period_to"):
            remittances.setdefault(remittance.hotel_id, remittance)

        rows = []
        day_count = (date_to - date_from).days + 1
        for hotel in page_hotels:
            merchant_contact = _hotel_merchant_contact(hotel)
            days = []
            for index in range(day_count):
                day = date_from + timedelta(days=index)
                stats = daily[(hotel.id, day)]
                days.append({
                    "date": day,
                    "count": stats["count"],
                    "amounts_by_currency": dict(stats["amounts"]),
                    "currency": next(iter(stats["amounts"])) if len(stats["amounts"]) == 1 else None,
                    "total_amount": next(iter(stats["amounts"].values())) if len(stats["amounts"]) == 1 else None,
                })
            remittance = remittances.get(hotel.id)
            rows.append({
                "hotel": {
                    "id": hotel.id,
                    "core_business_id": hotel.core_business_id,
                    "name": hotel.name,
                    "package": hotel.package,
                    "phone": merchant_contact["phone"],
                    "email": merchant_contact["email"],
                    "address": merchant_contact["address"],
                    "location": _snapshot_location(hotel),
                },
                "daily": days,
                "period_count": period[hotel.id]["count"],
                "period_amounts_by_currency": dict(period[hotel.id]["amounts"]),
                "total_booking_count": lifetime[hotel.id]["count"],
                "total_amounts_by_currency": dict(lifetime[hotel.id]["amounts"]),
                "refund_count": refund_counts.get(hotel.id, 0),
                "pending_follow_up_count": pending_counts.get(hotel.id, 0),
                "remittance": None if not remittance else {
                    "id": remittance.id,
                    "period_from": remittance.period_from,
                    "period_to": remittance.period_to,
                    "currency": remittance.currency,
                    "net_remittance_amount": remittance.net_remittance_amount,
                    "status": remittance.status,
                },
            })
        payload = _page_payload(rows, offset, limit, total_count)
        payload["date_from"] = date_from
        payload["date_to"] = date_to
        payload["summary"] = {
            "today_ota": sum(daily[(hotel.id, today)]["count"] for hotel in summary_hotels),
            "period_ota": sum(period[hotel.id]["count"] for hotel in summary_hotels),
            "today_ota_hotels": sum(bool(daily[(hotel.id, today)]["count"]) for hotel in summary_hotels),
            "period_ota_hotels": sum(bool(period[hotel.id]["count"]) for hotel in summary_hotels),
            "last_7_days_hotels": sum(bool(period[hotel.id]["count"]) for hotel in summary_hotels),
            "refund_hotels": sum(hotel.id in refunded_hotel_ids for hotel in summary_hotels),
            "inactive_hotels": sum(
                latest_date.get(hotel.id) is None or latest_date[hotel.id] < inactive_cutoff
                for hotel in summary_hotels
            ),
            "ota_only_hotels": sum(hotel.package == Hotel.Package.OTA for hotel in summary_hotels),
            "ota_pms_hotels": sum(hotel.package == Hotel.Package.OTA_PMS for hotel in summary_hotels),
        }
        return success(payload)


class BookingViewSet(BusinessScopedQuerysetMixin, FormattedResponseMixin, mixins.ListModelMixin, mixins.RetrieveModelMixin, viewsets.GenericViewSet):
    permission_classes = [HasBookingAdminKey]
    serializer_class = BookingSerializer
    filterset_fields = [
        "hotel", "status", "source", "source_name", "check_in", "check_out",
        "reference", "booking_code", "is_no_show",
    ]
    business_scoped = True
    business_lookup = "hotel__core_business_id"

    def get_object(self):
        booking = super().get_object()
        if self.request.method not in ('GET', 'HEAD', 'OPTIONS'):
            from booking.pms_room_access import require_pms_booking
            require_pms_booking(booking)
        return booking

    def get_serializer_class(self):
        if self.action == "retrieve":
            return BookingDetailSerializer
        return BookingSerializer

    def get_queryset(self):
        queryset = Booking.objects.select_related("hotel").prefetch_related(
                "rooms__nights", "rooms__room_type", "rooms__rate_plan",
                "rooms__assignments__physical_room", "guests__identity_documents", "add_ons", "payments",
                "invoices__lines", "invoices__receipts",
            )
        # Historical bookings remain readable after hotel inventory mode changes.
        if self.action == "retrieve":
            return self.scope_queryset(queryset)
        return self.scope_queryset(queryset.filter(
                # PMS always operates physical rooms; room_type_count is only
                # the OTA allotment and may be the hotel's currently selected
                # OTA mode.
                Q(
                    source=Booking.Source.PMS,
                    inventory_mode=Hotel.InventoryMode.PHYSICAL_ROOM,
                )
                | Q(
                    source=Booking.Source.OTA,
                    inventory_mode=F("hotel__inventory_mode"),
                )
                # Keep legacy inconsistent stays reachable so staff can see
                # and check them out instead of leaving rooms occupied forever.
                | Q(
                    status=Booking.Status.CHECKED_IN,
                    rooms__assignments__released_at__isnull=True,
                )
            ).distinct()
        )

    @staticmethod
    def _outstanding_invoices(booking):
        return [
            {
                "invoice_id": str(invoice.id),
                "invoice_number": invoice.invoice_number,
                "balance": str(invoice.balance),
                "currency": invoice.currency,
            }
            for invoice in booking.invoices.prefetch_related("receipts").exclude(status=Invoice.Status.VOID)
            if invoice.balance > 0
        ]

    @action(detail=True, methods=["get"], url_path="stay-bill")
    def stay_bill(self, request, pk=None):
        booking = self.get_object()
        from booking.pms_charges import payment_section, charge_data
        section = payment_section(booking, request)
        return success({
            "booking_id": str(booking.id),
            "booking_code": booking.booking_code,
            "booking_reference": booking.reference,
            "stay_status": booking.status,
            "currency": booking.currency,
            "invoices": InvoiceSerializer(booking.invoices.all(), many=True, context={"request": request}).data,
            "unbilled_charges": [charge_data(c) for c in booking.stay_charges.filter(status="unbilled")],
            "payment_section": section,
            **{key: section[key] for key in ("unbilled_total", "invoice_balance_total", "outstanding_balance", "can_check_out")},
        })

    @action(detail=True, methods=["post"], url_path="invoices")
    @transaction.atomic
    def create_booking_invoice(self, request, pk=None):
        booking = Booking.objects.select_for_update().get(pk=self.get_object().pk)
        serializer = InvoiceCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        invoice = create_invoice(
            booking,
            data["invoice_type"],
            data["lines"],
            discount_total=data["discount_total"],
            note=data["note"],
            add_to_booking_total=True,
            charge_scope=Invoice.ChargeScope.PMS,
            apply_config=True,
        )
        return success(
            InvoiceSerializer(invoice).data,
            status_code=status.HTTP_201_CREATED,
            status=status.HTTP_201_CREATED,
        )

    @action(detail=True, methods=["get", "patch"], url_path="check-in-form")
    @transaction.atomic
    def check_in_form(self, request, pk=None):
        logger.info("PublicBookingEstimateView POST request data: %s", request.data)
        booking = Booking.objects.select_for_update().select_related("hotel").get(
            pk=self.get_object().pk
        )
        _require_physical_room_pms_booking(booking)
        if booking.status not in [Booking.Status.CONFIRMED, Booking.Status.PENDING_PAYMENT, Booking.Status.WAITING_PAYMENT]:
            raise ValidationError("Only pending or confirmed reservations can use the check-in form.")
        updated_invoice = None
        if request.method == "PATCH":
            request_data = request.data.dict() if hasattr(request.data, "dict") else request.data.copy()
            nested_guests = {}
            nested_rooms = {}
            nested_add_ons = {}
            nested_payment = {}
            nested_invoice_adjustments = {"charges": {}, "taxes": {}}
            _collect_unindexed_invoice_adjustments(
                request.data, nested_invoice_adjustments,
            )
            identity_photos = {}
            guest_field_pattern = re.compile(
                r"^guests?\[(\d+)\]\[(?:['\"])?([a-zA-Z_][a-zA-Z0-9_]*)(?:['\"])?\]$"
            )
            room_field_pattern = re.compile(
                r"^rooms?\[(\d+)\]\[(?:['\"])?([a-zA-Z_][a-zA-Z0-9_]*)(?:['\"])?\]$"
            )
            room_preference_field_pattern = re.compile(
                r"^rooms?\[(\d+)\]\[(?:['\"])?preferences(?:['\"])?\]"
                r"\[(?:['\"])?([a-zA-Z_][a-zA-Z0-9_]*)(?:['\"])?\]$"
            )
            add_on_field_pattern = re.compile(
                r"^add_ons?\[(\d+)\]\[(?:['\"])?([a-zA-Z_][a-zA-Z0-9_]*)(?:['\"])?\]$"
            )
            payment_field_pattern = re.compile(
                r"^payment\[(?:['\"])?([a-zA-Z_][a-zA-Z0-9_]*)(?:['\"])?\]$"
            )
            invoice_amount_field_pattern = re.compile(
                r"^invoice_adjustments\[(charges|taxes)\]\[(\d+)\]"
                r"\[(?:['\"])?([a-zA-Z_][a-zA-Z0-9_]*)(?:['\"])?\]$"
            )
            invoice_rule_field_pattern = re.compile(
                r"^invoice_adjustments\[(discount|adjustment)\]"
                r"\[(?:['\"])?([a-zA-Z_][a-zA-Z0-9_]*)(?:['\"])?\]$"
            )
            for key, value in request.data.items():
                match = guest_field_pattern.match(key)
                if match:
                    index = int(match.group(1))
                    field = match.group(2)
                    if field in {"photo", "identity_photo"}:
                        if key in request.FILES:
                            identity_photos[index] = request.FILES[key]
                        continue
                    nested_guests.setdefault(index, {})[field] = value
                    continue
                room_preference_match = room_preference_field_pattern.match(key)
                if room_preference_match:
                    index = int(room_preference_match.group(1))
                    field = room_preference_match.group(2)
                    nested_rooms.setdefault(index, {}).setdefault("preferences", {})[field] = value
                    continue
                room_match = room_field_pattern.match(key)
                if room_match:
                    index = int(room_match.group(1))
                    field = room_match.group(2)
                    if field == "meal_plan_ids" and isinstance(value, str):
                        try:
                            value = json.loads(value)
                        except (TypeError, ValueError):
                            raise ValidationError({key: "Must be valid JSON."})
                        if not isinstance(value, list):
                            raise ValidationError({key: "Must be a JSON list."})
                    nested_rooms.setdefault(index, {})[field] = value
                    continue
                add_on_match = add_on_field_pattern.match(key)
                if add_on_match:
                    index = int(add_on_match.group(1))
                    field = add_on_match.group(2)
                    if field == "configuration" and isinstance(value, str):
                        try:
                            value = json.loads(value)
                        except (TypeError, ValueError):
                            raise ValidationError({key: "Must be valid JSON."})
                    nested_add_ons.setdefault(index, {})[field] = value
                    continue
                payment_match = payment_field_pattern.match(key)
                if payment_match:
                    nested_payment[payment_match.group(1)] = value
                    continue
                invoice_amount_match = invoice_amount_field_pattern.match(key)
                if invoice_amount_match:
                    if _is_repeated_indexed_invoice_adjustment(request.data, key):
                        continue
                    category = invoice_amount_match.group(1)
                    index = int(invoice_amount_match.group(2))
                    field = invoice_amount_match.group(3)
                    nested_invoice_adjustments[category].setdefault(index, {})[field] = value
                    continue
                invoice_rule_match = invoice_rule_field_pattern.match(key)
                if invoice_rule_match:
                    category = invoice_rule_match.group(1)
                    field = invoice_rule_match.group(2)
                    nested_invoice_adjustments.setdefault(category, {})[field] = value
            if nested_guests:
                indexes = sorted(nested_guests)
                if indexes != list(range(len(indexes))):
                    raise ValidationError({"guests": "Guest indexes must start at 0 and be consecutive."})
                request_data["guests"] = [nested_guests[index] for index in indexes]
            elif isinstance(request_data.get("guests"), str):
                try:
                    request_data["guests"] = json.loads(request_data["guests"])
                except (TypeError, ValueError):
                    raise ValidationError({"guests": "Must be valid JSON when using multipart/form-data."})
            if nested_rooms:
                indexes = sorted(nested_rooms)
                if indexes != list(range(len(indexes))):
                    raise ValidationError({"rooms": "Room indexes must start at 0 and be consecutive."})
                normalized_rooms = []
                for index in indexes:
                    room_data = nested_rooms[index]
                    physical_room_id = room_data.pop("physical_room_id", None)
                    if physical_room_id is not None:
                        physical_room = PhysicalRoom.objects.select_related("room_type").filter(
                            id=physical_room_id,
                            hotel=booking.hotel,
                            is_active=True,
                        ).first()
                        if not physical_room:
                            raise ValidationError({
                                f"rooms[{index}][physical_room_id]": "Selected physical room is unavailable."
                            })
                        room_data["core_room_type_id"] = physical_room.room_type.core_room_type_id
                        room_data["physical_room_ids"] = [physical_room.id]
                        room_data.setdefault("quantity", 1)
                    normalized_rooms.append(room_data)
                request_data["rooms"] = normalized_rooms
            elif isinstance(request_data.get("rooms"), str):
                try:
                    request_data["rooms"] = json.loads(request_data["rooms"])
                except (TypeError, ValueError):
                    raise ValidationError({"rooms": "Must be valid JSON when using multipart/form-data."})
            if nested_add_ons:
                indexes = sorted(nested_add_ons)
                if indexes != list(range(len(indexes))):
                    raise ValidationError({"add_ons": "Add-on indexes must start at 0 and be consecutive."})
                request_data["add_ons"] = [nested_add_ons[index] for index in indexes]
            elif isinstance(request_data.get("add_ons"), str):
                try:
                    request_data["add_ons"] = json.loads(request_data["add_ons"])
                except (TypeError, ValueError):
                    raise ValidationError({"add_ons": "Must be valid JSON when using multipart/form-data."})
            if nested_payment:
                request_data["payment"] = nested_payment
            elif isinstance(request_data.get("payment"), str):
                try:
                    request_data["payment"] = json.loads(request_data["payment"])
                except (TypeError, ValueError):
                    raise ValidationError({"payment": "Must be valid JSON when using multipart/form-data."})
            has_nested_invoice_adjustments = any(
                nested_invoice_adjustments.get(category)
                for category in ("charges", "taxes", "discount", "adjustment")
            )
            if has_nested_invoice_adjustments:
                normalized_adjustments = {}
                for category in ("charges", "taxes"):
                    indexed = nested_invoice_adjustments[category]
                    indexes = sorted(indexed)
                    if indexes != list(range(len(indexes))):
                        raise ValidationError({
                            f"invoice_adjustments.{category}": (
                                f"{category.title()} indexes must start at 0 and be consecutive."
                            )
                        })
                    normalized_adjustments[category] = [indexed[index] for index in indexes]
                for category in ("discount", "adjustment"):
                    if nested_invoice_adjustments.get(category):
                        normalized_adjustments[category] = nested_invoice_adjustments[category]
                request_data["invoice_adjustments"] = normalized_adjustments
            elif isinstance(request_data.get("invoice_adjustments"), str):
                try:
                    request_data["invoice_adjustments"] = json.loads(
                        request_data["invoice_adjustments"]
                    )
                except (TypeError, ValueError):
                    raise ValidationError({
                        "invoice_adjustments": "Must be valid JSON when using multipart/form-data."
                    })
            serializer = CheckInFormUpdateSerializer(
                data=request_data, partial=True, context={"booking": booking},
            )
            serializer.is_valid(raise_exception=True)
            data = serializer.validated_data
            guest_updates = data.pop("guests", [])
            payment_data = data.pop("payment", None)
            invoice_adjustments_supplied = "invoice_adjustments" in data
            invoice_adjustments = data.pop("invoice_adjustments", None)
            previous_editable_invoice = booking.invoices.filter(
                charge_scope=Invoice.ChargeScope.PMS,
                status__in=[Invoice.Status.OPEN, Invoice.Status.PARTIALLY_PAID],
            ).order_by("issued_at", "id").first()
            previous_manual_adjustments = (
                ((previous_editable_invoice.charge_snapshot or {}).get("manual_adjustments") or {}).get("input")
                if previous_editable_invoice else None
            )
            data.pop("workflow", None)
            booking = update_reservation_for_check_in(
                booking,
                data,
                replace_payment=payment_data is not None,
            )
            if invoice_adjustments_supplied or previous_manual_adjustments is not None:
                updated_invoice = apply_check_in_invoice_adjustments(
                    booking,
                    invoice_adjustments if invoice_adjustments_supplied else previous_manual_adjustments,
                )
            else:
                updated_invoice = booking.invoices.filter(
                    charge_scope=Invoice.ChargeScope.PMS,
                    status__in=[Invoice.Status.OPEN, Invoice.Status.PARTIALLY_PAID],
                ).order_by("issued_at", "id").first()
            existing_guests = list(booking.guests.order_by("id"))
            for guest_index, guest_data in enumerate(guest_updates):
                guest_id = guest_data.pop("id", None)
                if guest_data.get("is_primary"):
                    booking.guests.update(is_primary=False)
                if not guest_id and guest_index < len(existing_guests):
                    guest_id = existing_guests[guest_index].id
                if guest_id:
                    guest = booking.guests.filter(id=guest_id).first()
                    if not guest:
                        raise ValidationError({"guests": f"Guest {guest_id} does not belong to this booking."})
                    for field, value in guest_data.items():
                        setattr(guest, field, value)
                    guest.save()
                    sync_guest_profile(guest)
                else:
                    guest = Guest.objects.create(booking=booking, **guest_data)
                    sync_guest_profile(guest)
            if identity_photos:
                current_guests = list(booking.guests.order_by("id"))
                for guest_index, file in identity_photos.items():
                    if guest_index >= len(current_guests):
                        raise ValidationError({f"guest[{guest_index}][photo]": "Guest index does not exist."})
                    guest = current_guests[guest_index]
                    GuestIdentityDocument.objects.update_or_create(
                        guest=guest,
                        document_type=GuestIdentityDocument.DocumentType.IDENTITY_PHOTO,
                        defaults={
                            "document_number": (
                                guest.identity_number or guest.nrc_number or guest.passport_number or ""
                            ),
                            "file": file,
                            "is_verified": False,
                            "verified_at": None,
                            "verified_by_core_user_id": None,
                        },
                    )
            if payment_data is not None:
                # During the demo phase the check-in form is the authoritative
                # payment snapshot. Rebuild it after repricing instead of
                # combining it with payments captured during reservation.
                replace_booking_payment_snapshot(booking, payment_data)
                if updated_invoice:
                    updated_invoice.refresh_from_db()
        booking = self.get_queryset().prefetch_related("guests__identity_documents").get(pk=booking.pk)
        if request.method == "PATCH" and booking.source == Booking.Source.OTA:
            transaction.on_commit(
                lambda: create_and_queue_ota_booking_notification(str(booking.id), "updated")
            )
        return success({
            "booking": BookingSerializer(booking, context={"request": request}).data,
            "verification": _check_in_readiness(booking),
            "payment_summary": _payment_summary(booking),
            "invoice": (
                InvoiceSerializer(updated_invoice, context={"request": request}).data
                if updated_invoice else None
            ),
        })

    @action(detail=True, methods=["post"], url_path="guest-identity-document")
    @transaction.atomic
    def guest_identity_document(self, request, pk=None):
        booking = self.get_object()
        if booking.status not in [Booking.Status.PENDING_PAYMENT, Booking.Status.WAITING_PAYMENT, Booking.Status.CONFIRMED]:
            raise ValidationError("Identity documents can only be updated before check-in.")
        serializer = GuestIdentityDocumentUploadSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        guest = booking.guests.filter(id=data["guest_id"]).first()
        if not guest:
            raise ValidationError({"guest_id": "Guest does not belong to this booking."})
        document, _created = GuestIdentityDocument.objects.update_or_create(
            guest=guest,
            document_type=data["document_type"],
            defaults={
                "document_number": data.get("document_number", ""),
                "file": data["file"],
                "is_verified": False,
                "verified_at": None,
                "verified_by_core_user_id": None,
            },
        )
        return success(
            GuestIdentityDocumentSerializer(document, context={"request": request}).data,
            status_code=status.HTTP_201_CREATED,
            status=status.HTTP_201_CREATED,
        )

    @action(
        detail=True,
        methods=["get"],
        url_path=r"identity-documents/(?P<document_id>[^/.]+)/download",
    )
    def download_identity_document(self, request, pk=None, document_id=None):
        booking = self.get_object()
        document = GuestIdentityDocument.objects.filter(
            id=document_id,
            guest__booking=booking,
        ).first()
        if not document or not document.file:
            raise NotFound("Identity document not found.")
        return redirect(document.file.url)

    @action(detail=True, methods=["post"])
    @transaction.atomic
    def payment(self, request, pk=None):
        booking = Booking.objects.select_for_update().get(pk=self.get_object().pk)
        serializer = PaymentCreateSerializer(data=request.data, context={"booking": booking})
        # Replay must be checked before validation of the now-lower invoice balance.
        key = request.headers.get("Idempotency-Key")
        def pay():
            serializer.is_valid(raise_exception=True)
            payment = record_payment(booking, serializer.validated_data)
            return PaymentSerializer(payment, context={"request": request}).data
        if key:
            from booking.pms_charge_views import idempotent_operation
            result = idempotent_operation(booking, key, {"operation": "payment", "body": request.data}, pay)
        else:
            result = pay()
        return success(result, status_code=status.HTTP_201_CREATED, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=["post"])
    def cancel(self, request, pk=None):
        booking = cancel_booking(self.get_object())
        return success(BookingSerializer(booking).data)

    @action(detail=True, methods=["post"])
    def refund(self, request, pk=None):
        serializer = RefundCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        payment = Payment.objects.filter(id=serializer.validated_data["payment_id"], booking=self.get_object()).first()
        if not payment:
            raise NotFound("Payment not found for this booking.")
        payment = refund_payment(payment, serializer.validated_data["amount"], serializer.validated_data.get("provider_reference", ""))
        return success(PaymentSerializer(payment).data)

    @action(detail=True, methods=["get"], url_path="refund-quote")
    def refund_quote(self, request, pk=None):
        return success(calculate_refund_quote(self.get_object()))

    @action(detail=True, methods=["get", "post", "patch"], url_path="hotel-ota-status")
    def hotel_ota_status(self, request, pk=None):
        from booking.hotel_ota_actions import update_hotel_ota_status
        if request.method == "GET":
            booking = self.get_object()
            return success({"booking_id": str(booking.pk), **booking.hotel_ota_status_payload,
                "history": list(booking.hotel_ota_actions.values("id", "status", "previous_status",
                    "note", "release_inventory", "actor_id", "created_at"))})
        booking = update_hotel_ota_status(self.get_object(),
            status=request.data.get("status"), release_inventory=request.data.get("release_inventory", True),
            note=request.data.get("note", ""), actor_id=getattr(request.user, "id", ""))
        data = BookingSerializer(booking, context={"request": request}).data
        for room in data.get("rooms", []):
            room["nights"] = booking.nights
            room["room_type_id"] = int(room["room_type_id"])
        return success(data)

    @action(detail=True, methods=["post", "patch"], url_path="no-show")
    def no_show(self, request, pk=None):
        booking = self.get_object()
        if booking.source != Booking.Source.OTA:
            raise ValidationError({"booking": "Only OTA bookings can be marked as no-show."})
        if booking.hotel.package not in {Hotel.Package.OTA, Hotel.Package.OTA_PMS}:
            raise PermissionDenied("No-show is available only for OTA and OTA + PMS hotels.")

        is_no_show = request.data.get("is_no_show", True)
        if not isinstance(is_no_show, bool):
            raise ValidationError({"is_no_show": "Must be a boolean."})

        # Deliberately bypass Booking.save() so this action changes only this flag.
        Booking.objects.filter(pk=booking.pk).update(is_no_show=is_no_show)
        booking.is_no_show = is_no_show
        return success(BookingSerializer(booking, context={"request": request}).data)

    @action(detail=True, methods=["post"], url_path="assign-room")
    @transaction.atomic
    def assign_room(self, request, pk=None):
        serializer = RoomAssignmentCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        booking = Booking.objects.select_for_update().select_related("hotel").get(
            pk=self.get_object().pk
        )
        _require_physical_room_pms_booking(booking)
        if booking.status != Booking.Status.CONFIRMED:
            raise ValidationError("Only a confirmed booking can be assigned a physical room.")
        booking_room = booking.rooms.filter(id=serializer.validated_data["booking_room_id"]).first()
        room = PhysicalRoom.objects.select_for_update().filter(id=serializer.validated_data["physical_room_id"], hotel=booking.hotel, is_active=True).first()
        if not booking_room or not room or room.room_type_id != booking_room.room_type_id:
            raise ValidationError("The physical room does not match this booking room.")
        if room.status != PhysicalRoom.Status.VACANT:
            raise ValidationError("Only a vacant physical room can be assigned.")
        validate_assignment_preferences(booking_room, room)
        if booking_room.assignments.filter(released_at__isnull=True).count() >= booking_room.quantity:
            raise ValidationError("All requested rooms have already been assigned.")
        overlapping_statuses = [Booking.Status.PENDING_PAYMENT, Booking.Status.WAITING_PAYMENT, Booking.Status.CONFIRMED, Booking.Status.CHECKED_IN]
        overlap = RoomAssignment.objects.filter(
            physical_room=room,
            released_at__isnull=True,
            booking_room__booking__status__in=overlapping_statuses,
            booking_room__booking__check_in__lt=booking.check_out,
            booking_room__booking__check_out__gt=booking.check_in,
        ).exists()
        if overlap:
            raise ValidationError("This physical room is assigned to an overlapping booking.")
        if PhysicalRoomBlock.objects.filter(
            physical_room=room, is_active=True,
            start_date__lt=booking.check_out, end_date__gte=booking.check_in,
        ).exists():
            raise ValidationError("This physical room is blocked for one or more stay dates.")
        assignment = RoomAssignment.objects.create(booking_room=booking_room, physical_room=room)
        _record_room_history(
            room,
            PhysicalRoomActionHistory.Action.ROOM_ASSIGNED,
            request=request,
            booking=booking,
            new_status=room.status,
            note=booking.special_request,
            metadata={"assignment_id": assignment.id},
        )
        return success(
            RoomAssignmentSerializer(assignment).data,
            status_code=status.HTTP_201_CREATED,
            status=status.HTTP_201_CREATED,
        )

    @action(detail=True, methods=["post"], url_path="unassign-room")
    @transaction.atomic
    def unassign_room(self, request, pk=None):
        serializer = RoomUnassignmentSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        booking = self.get_object()
        if booking.status != Booking.Status.CONFIRMED:
            raise ValidationError("Only a confirmed, not-yet-checked-in booking can be unassigned.")
        assignment = RoomAssignment.objects.select_for_update().filter(
            id=serializer.validated_data["assignment_id"],
            booking_room__booking=booking,
            released_at__isnull=True,
        ).first()
        if not assignment:
            raise NotFound("Active room assignment not found for this booking.")
        assignment.released_at = timezone.now()
        assignment.save(update_fields=["released_at"])
        _record_room_history(
            assignment.physical_room,
            PhysicalRoomActionHistory.Action.ROOM_UNASSIGNED,
            request=request,
            booking=booking,
            old_status=assignment.physical_room.status,
            note=booking.special_request,
            metadata={"assignment_id": assignment.id},
        )
        return success(RoomAssignmentSerializer(assignment).data)

    @action(detail=True, methods=["post"], url_path="change-room")
    @transaction.atomic
    def change_room(self, request, pk=None):
        serializer = RoomChangeSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        booking = self.get_queryset().select_related("hotel").get(pk=self.get_object().pk)
        _require_physical_room_pms_booking(booking)
        if booking.status not in [Booking.Status.CONFIRMED, Booking.Status.CHECKED_IN]:
            raise ValidationError("Only confirmed or checked-in bookings can change rooms.")
        assignment = RoomAssignment.objects.select_for_update().select_related("physical_room", "booking_room").filter(
            id=serializer.validated_data["assignment_id"],
            booking_room__booking=booking,
            released_at__isnull=True,
        ).first()
        if not assignment:
            raise NotFound("Active room assignment not found for this booking.")
        new_room = PhysicalRoom.objects.select_for_update().filter(
            id=serializer.validated_data["physical_room_id"],
            hotel=booking.hotel,
            room_type_id=assignment.booking_room.room_type_id,
            is_active=True,
            status=PhysicalRoom.Status.VACANT,
        ).first()
        if not new_room:
            raise ValidationError("The new room must be active, vacant, and have the same room type.")
        validate_assignment_preferences(assignment.booking_room, new_room)
        overlap = RoomAssignment.objects.filter(
            physical_room=new_room,
            released_at__isnull=True,
            booking_room__booking__status__in=[Booking.Status.CONFIRMED, Booking.Status.CHECKED_IN],
            booking_room__booking__check_in__lt=booking.check_out,
            booking_room__booking__check_out__gt=booking.check_in,
        ).exists()
        if overlap:
            raise ValidationError("The new room is assigned to an overlapping booking.")
        if PhysicalRoomBlock.objects.filter(
            physical_room=new_room, is_active=True,
            start_date__lt=booking.check_out, end_date__gte=booking.check_in,
        ).exists():
            raise ValidationError("The new room is blocked for one or more stay dates.")
        old_room = assignment.physical_room
        assignment.released_at = timezone.now()
        assignment.save(update_fields=["released_at"])
        new_assignment = RoomAssignment.objects.create(
            booking_room=assignment.booking_room,
            physical_room=new_room,
        )
        if booking.status == Booking.Status.CHECKED_IN:
            old_room.status = PhysicalRoom.Status.CLEANING
            old_room.save(update_fields=["status"])
            new_room.status = PhysicalRoom.Status.OCCUPIED
            new_room.save(update_fields=["status"])
        _record_room_history(
            old_room,
            PhysicalRoomActionHistory.Action.ROOM_CHANGED,
            request=request,
            booking=booking,
            old_status=PhysicalRoom.Status.OCCUPIED if booking.status == Booking.Status.CHECKED_IN else old_room.status,
            new_status=old_room.status,
            note=booking.special_request,
            metadata={"direction": "from", "new_physical_room_id": new_room.id},
        )
        _record_room_history(
            new_room,
            PhysicalRoomActionHistory.Action.ROOM_CHANGED,
            request=request,
            booking=booking,
            old_status=PhysicalRoom.Status.VACANT,
            new_status=new_room.status,
            note=booking.special_request,
            metadata={"direction": "to", "old_physical_room_id": old_room.id, "assignment_id": new_assignment.id},
        )
        return success(RoomAssignmentSerializer(new_assignment).data)

    @action(detail=True, methods=["post"], url_path="check-in")
    @transaction.atomic
    def check_in(self, request, pk=None):
        logger.info("Booking check-in request data: %s", request.data)
        serializer = CheckInConfirmSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        if not serializer.validated_data["verification_confirmed"]:
            raise ValidationError({"verification_confirmed": "Hotel admin verification is required."})
        booking = Booking.objects.select_for_update().select_related("hotel").get(
            pk=self.get_object().pk
        )
        if booking.hotel_ota_inventory_released:
            raise ValidationError("This OTA booking has released its inventory and cannot be checked in.")
        _require_physical_room_pms_booking(booking)
        if booking.status != Booking.Status.CONFIRMED:
            raise ValidationError("Only a confirmed booking can check in.")
        assigned_room_ids = RoomAssignment.objects.filter(
            booking_room__booking=booking,
            released_at__isnull=True,
        ).values_list("physical_room_id", flat=True)
        assigned_rooms = PhysicalRoom.objects.select_for_update().filter(id__in=assigned_room_ids)
        for physical_room in assigned_rooms:
            if physical_room.status != PhysicalRoom.Status.OCCUPIED:
                continue
            has_other_checked_in_stay = RoomAssignment.objects.filter(
                physical_room=physical_room,
                released_at__isnull=True,
                booking_room__booking__status=Booking.Status.CHECKED_IN,
            ).exclude(booking_room__booking=booking).exists()
            if not has_other_checked_in_stay:
                # Repair legacy state: reserved/confirmed rooms must remain vacant
                # until this final check-in transaction succeeds.
                physical_room.status = PhysicalRoom.Status.VACANT
                physical_room.save(update_fields=["status"])
        readiness = _check_in_readiness(booking)
        if not readiness["can_check_in"]:
            raise ValidationError({
                "check_in": "Required guest documents or room assignments are incomplete.",
                "missing_fields": readiness["missing_fields"],
            })
        assignments = RoomAssignment.objects.filter(booking_room__booking=booking, released_at__isnull=True).select_related("physical_room")
        if assignments.count() < sum(booking.rooms.values_list("quantity", flat=True)):
            raise ValidationError("Assign all physical rooms before check-in.")
        if any(assignment.physical_room.status != PhysicalRoom.Status.VACANT for assignment in assignments):
            raise ValidationError("All assigned physical rooms must be vacant before check-in.")
        checked_in_rooms = [assignment.physical_room for assignment in assignments]
        PhysicalRoom.objects.filter(id__in=[room.id for room in checked_in_rooms]).update(status=PhysicalRoom.Status.OCCUPIED)
        booking.status = Booking.Status.CHECKED_IN
        booking.checked_in_at = timezone.now()
        booking.checked_in_by_core_user_id = _core_user_id(request)
        booking.check_in_verification_note = serializer.validated_data.get("verification_note", "")
        GuestIdentityDocument.objects.filter(guest__booking=booking).update(
            is_verified=True,
            verified_at=booking.checked_in_at,
            verified_by_core_user_id=booking.checked_in_by_core_user_id,
        )
        booking.save(update_fields=[
            "status", "checked_in_at", "checked_in_by_core_user_id",
            "check_in_verification_note", "updated_at",
        ])
        for room in checked_in_rooms:
            _record_room_history(
                room,
                PhysicalRoomActionHistory.Action.CHECKED_IN,
                request=request,
                booking=booking,
                old_status=PhysicalRoom.Status.VACANT,
                new_status=PhysicalRoom.Status.OCCUPIED,
                note=booking.check_in_verification_note,
                metadata={"checked_in_at": booking.checked_in_at.isoformat()},
            )
        return success(BookingSerializer(booking).data)


    @action(detail=True, methods=["post"], url_path="check-out")
    @transaction.atomic
    def check_out(self, request, pk=None):
        booking = Booking.objects.select_for_update().get(pk=self.get_object().pk)
        if booking.status != Booking.Status.CHECKED_IN:
            raise ValidationError("Only a checked-in booking can check out.")
        from booking.pms_charges import require_no_unbilled_charges
        require_no_unbilled_charges(booking)
        outstanding = self._outstanding_invoices(booking)
        if outstanding:
            raise ValidationError({
                "invoices": "Every invoice must be fully paid before checkout.",
                "outstanding_invoices": outstanding,
            })
        # A checked-in booking remains counted in reserved_rooms until checkout.
        # Release that commitment together with its physical-room assignment so
        # the cleaned room can be sold again (including an early checkout).
        release_checked_in_booking_inventory(booking)
        assignments = list(RoomAssignment.objects.filter(
            booking_room__booking=booking, released_at__isnull=True,
        ).select_related("physical_room"))
        checked_out_at = timezone.now()
        PhysicalRoom.objects.filter(id__in=[item.physical_room_id for item in assignments]).update(
            status=PhysicalRoom.Status.CLEANING,
        )
        RoomAssignment.objects.filter(id__in=[item.id for item in assignments]).update(released_at=checked_out_at)
        booking.status = Booking.Status.CHECKED_OUT
        booking.save(update_fields=["status", "updated_at"])
        for assignment in assignments:
            _record_room_history(
                assignment.physical_room,
                PhysicalRoomActionHistory.Action.CHECKED_OUT,
                request=request,
                booking=booking,
                old_status=PhysicalRoom.Status.OCCUPIED,
                new_status=PhysicalRoom.Status.CLEANING,
                note=booking.special_request,
                metadata={"checked_out_at": checked_out_at.isoformat()},
            )
            _record_room_history(
                assignment.physical_room,
                PhysicalRoomActionHistory.Action.CLEANING_STARTED,
                request=request,
                booking=booking,
                old_status=PhysicalRoom.Status.OCCUPIED,
                new_status=PhysicalRoom.Status.CLEANING,
                metadata={"checked_out_at": checked_out_at.isoformat()},
            )
        return success(BookingSerializer(booking).data)

    @action(detail=True, methods=["post"], url_path="check-out-room")
    @transaction.atomic
    def check_out_room(self, request, pk=None):
        serializer = SingleRoomCheckOutSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        booking = Booking.objects.select_for_update().get(pk=self.get_object().pk)
        if booking.status != Booking.Status.CHECKED_IN:
            raise ValidationError("Only a checked-in booking can check out a room.")
        from booking.pms_charges import require_no_unbilled_charges
        require_no_unbilled_charges(booking)
        outstanding = self._outstanding_invoices(booking)
        if outstanding:
            raise ValidationError({
                "invoices": "Every invoice must be fully paid before checkout.",
                "outstanding_invoices": outstanding,
            })
        assignment = RoomAssignment.objects.select_for_update().select_related(
            "physical_room", "booking_room__room_type", "booking_room__booking",
        ).filter(
            id=serializer.validated_data["assignment_id"],
            booking_room__booking=booking,
            released_at__isnull=True,
        ).first()
        if not assignment:
            raise NotFound("Active room assignment not found for this booking.")

        checked_out_at = timezone.now()
        release_checked_in_room_inventory(assignment)
        room = assignment.physical_room
        room.status = PhysicalRoom.Status.CLEANING
        room.save(update_fields=["status"])
        assignment.released_at = checked_out_at
        assignment.save(update_fields=["released_at"])

        remaining_rooms = RoomAssignment.objects.filter(
            booking_room__booking=booking,
            released_at__isnull=True,
        ).count()
        if remaining_rooms == 0:
            booking.status = Booking.Status.CHECKED_OUT
            booking.save(update_fields=["status", "updated_at"])

        event_metadata = {
            "assignment_id": assignment.id,
            "checked_out_at": checked_out_at.isoformat(),
            "remaining_checked_in_rooms": remaining_rooms,
        }
        _record_room_history(
            room,
            PhysicalRoomActionHistory.Action.CHECKED_OUT,
            request=request,
            booking=booking,
            old_status=PhysicalRoom.Status.OCCUPIED,
            new_status=PhysicalRoom.Status.CLEANING,
            note=booking.special_request,
            metadata=event_metadata,
        )
        _record_room_history(
            room,
            PhysicalRoomActionHistory.Action.CLEANING_STARTED,
            request=request,
            booking=booking,
            old_status=PhysicalRoom.Status.OCCUPIED,
            new_status=PhysicalRoom.Status.CLEANING,
            metadata=event_metadata,
        )
        return success({
            "booking": BookingSerializer(booking).data,
            "checked_out_assignment_id": assignment.id,
            "checked_out_physical_room_id": room.id,
            "remaining_checked_in_rooms": remaining_rooms,
        })


class WalkInBookingView(APIView):
    permission_classes = [HasBookingAdminKey]
    business_scoped = True

    def post(self, request):
        serializer = WalkInBookingCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        booking = create_walk_in_booking(
            serializer.validated_data,
            idempotency_key=request.headers.get("Idempotency-Key"),
            core_business_id=getattr(request, "booking_core_business_id", None),
            check_in_immediately=True,
        )
        _record_booking_room_assignments(
            booking, request, PhysicalRoomActionHistory.Action.CHECKED_IN,
        )
        return success(
            BookingSerializer(booking, context={"request": request}).data,
            status_code=status.HTTP_201_CREATED,
            status=status.HTTP_201_CREATED,
        )


class WalkInBookingV2View(APIView):
    permission_classes = [HasBookingAdminKey]
    business_scoped = True

    @transaction.atomic
    def post(self, request):
        data = request.data.dict() if hasattr(request.data, "dict") else request.data.copy()
        nested_guests = {}
        nested_identity_photos = {}
        nested_payment = {}
        nested_add_ons = {}
        nested_rooms = {}
        guest_field_pattern = re.compile(
            r"^guests?\[(\d+)\]\[(?:['\"])?([a-zA-Z_][a-zA-Z0-9_]*)(?:['\"])?\]$"
        )
        payment_field_pattern = re.compile(
            r"^payment\[(?:['\"])?([a-zA-Z_][a-zA-Z0-9_]*)(?:['\"])?\]$"
        )
        add_on_field_pattern = re.compile(
            r"^add_ons?\[(\d+)\]\[(?:['\"])?([a-zA-Z_][a-zA-Z0-9_]*)(?:['\"])?\]$"
        )
        room_field_pattern = re.compile(
            r"^rooms?\[(\d+)\]\[(?:['\"])?([a-zA-Z_][a-zA-Z0-9_]*)(?:['\"])?\]$"
        )
        room_preference_field_pattern = re.compile(
            r"^rooms?\[(\d+)\]\[(?:['\"])?preferences(?:['\"])?\]"
            r"\[(?:['\"])?([a-zA-Z_][a-zA-Z0-9_]*)(?:['\"])?\]$"
        )
        for key, value in request.data.items():
            match = guest_field_pattern.match(key)
            if match:
                index = int(match.group(1))
                field = match.group(2)
                if field in {"photo", "identity_photo"}:
                    if key in request.FILES:
                        nested_identity_photos[index] = request.FILES[key]
                    continue
                nested_guests.setdefault(index, {})[field] = value
                continue

            payment_match = payment_field_pattern.match(key)
            if payment_match:
                nested_payment[payment_match.group(1)] = value
                continue
            add_on_match = add_on_field_pattern.match(key)
            if add_on_match:
                index = int(add_on_match.group(1))
                field = add_on_match.group(2)
                if field == "configuration" and isinstance(value, str):
                    try:
                        value = json.loads(value)
                    except (TypeError, ValueError):
                        raise ValidationError({key: "Must be valid JSON."})
                nested_add_ons.setdefault(index, {})[field] = value
                continue
            room_preference_match = room_preference_field_pattern.match(key)
            if room_preference_match:
                index = int(room_preference_match.group(1))
                field = room_preference_match.group(2)
                nested_rooms.setdefault(index, {}).setdefault("preferences", {})[field] = value
                continue
            room_match = room_field_pattern.match(key)
            if room_match:
                index = int(room_match.group(1))
                field = room_match.group(2)
                if field in {"preferences", "meal_plan_ids"} and isinstance(value, str):
                    try:
                        value = json.loads(value)
                    except (TypeError, ValueError):
                        raise ValidationError({key: "Must be valid JSON."})
                    if field == "meal_plan_ids" and not isinstance(value, list):
                        raise ValidationError({key: "Must be a JSON list."})
                nested_rooms.setdefault(index, {})[field] = value

        if nested_guests:
            indexes = sorted(nested_guests)
            if indexes != list(range(len(indexes))):
                raise ValidationError({"guests": "Guest indexes must start at 0 and be consecutive."})
            data["guests"] = [nested_guests[index] for index in indexes]
        if nested_payment:
            data["payment"] = nested_payment
        if nested_add_ons:
            indexes = sorted(nested_add_ons)
            if indexes != list(range(len(indexes))):
                raise ValidationError({"add_ons": "Add-on indexes must start at 0 and be consecutive."})
            data["add_ons"] = [nested_add_ons[index] for index in indexes]
        if nested_rooms:
            indexes = sorted(nested_rooms)
            if indexes != list(range(len(indexes))):
                raise ValidationError({"rooms": "Room indexes must start at 0 and be consecutive."})
            data["rooms"] = [nested_rooms[index] for index in indexes]

        for field in ("guests", "payment", "preferences", "add_ons", "rooms"):
            raw_value = data.get(field)
            if isinstance(raw_value, str):
                try:
                    data[field] = json.loads(raw_value)
                except (TypeError, ValueError):
                    raise ValidationError({field: "Must be valid JSON when using multipart/form-data."})

        serializer = WalkInBookingCreateSerializer(data=data)
        serializer.is_valid(raise_exception=True)
        guests_data = serializer.validated_data["guests"]
        identity_photos = []
        for index, guest_data in enumerate(guests_data):
            file = (
                nested_identity_photos.get(index)
                or request.FILES.get(f"guest_identity_photo_{index}")
                or request.FILES.get(f"guests[{index}][identity_photo]")
            )
            if file:
                identity_photos.append((index, file, guest_data))

        booking = create_walk_in_booking(
            serializer.validated_data,
            idempotency_key=request.headers.get("Idempotency-Key"),
            core_business_id=getattr(request, "booking_core_business_id", None),
            check_in_immediately=False,
        )
        if serializer.validated_data["workflow"] == "reservation":
            _record_booking_room_assignments(
                booking, request, PhysicalRoomActionHistory.Action.RESERVED,
            )
        created_guests = list(booking.guests.order_by("id"))
        for index, file, guest_data in identity_photos:
            if index >= len(created_guests):
                raise ValidationError({f"guest_identity_photo_{index}": "Guest index does not exist."})
            GuestIdentityDocument.objects.create(
                guest=created_guests[index],
                document_type=GuestIdentityDocument.DocumentType.IDENTITY_PHOTO,
                document_number=(
                    guest_data.get("identity_number")
                    or guest_data.get("nrc_number")
                    or guest_data.get("passport_number")
                    or ""
                ),
                file=file,
            )
        return success(
            {
                "booking": BookingSerializer(booking, context={"request": request}).data,
                "verification": _check_in_readiness(booking),
                "payment_summary": _payment_summary(booking),
                "next_action": {
                    "type": "complete_check_in",
                    "url": f"/api/v1/admin/bookings/{booking.id}/check-in-form/",
                },
            },
            status_code=status.HTTP_201_CREATED,
            status=status.HTTP_201_CREATED,
        )


class AdminReservationView(APIView):
    permission_classes = [HasBookingAdminKey]
    parser_classes = [MultiPartParser, FormParser, JSONParser]
    business_scoped = True

    @staticmethod
    def _multipart_data(request):
        data = request.data.dict() if hasattr(request.data, "dict") else request.data.copy()
        nested_guests = {}
        identity_photos = {}
        nested_payment = {}
        nested_rooms = {}
        nested_invoice_adjustments = {"charges": {}, "taxes": {}}
        _collect_unindexed_invoice_adjustments(
            request.data, nested_invoice_adjustments,
        )
        guest_pattern = re.compile(
            r"^guests?\[(\d+)\]\[(?:['\"])?([a-zA-Z_][a-zA-Z0-9_]*)(?:['\"])?\]$"
        )
        payment_pattern = re.compile(
            r"^payment\[(?:['\"])?([a-zA-Z_][a-zA-Z0-9_]*)(?:['\"])?\]$"
        )
        room_pattern = re.compile(
            r"^rooms?\[(\d+)\]\[(?:['\"])?([a-zA-Z_][a-zA-Z0-9_]*)(?:['\"])?\]$"
        )
        room_preference_pattern = re.compile(
            r"^rooms?\[(\d+)\]\[(?:['\"])?preferences(?:['\"])?\]"
            r"\[(?:['\"])?([a-zA-Z_][a-zA-Z0-9_]*)(?:['\"])?\]$"
        )
        invoice_amount_pattern = re.compile(
            r"^invoice_adjustments\[(charges|taxes)\]\[(\d+)\]"
            r"\[(?:['\"])?([a-zA-Z_][a-zA-Z0-9_]*)(?:['\"])?\]$"
        )
        invoice_rule_pattern = re.compile(
            r"^invoice_adjustments\[(discount|adjustment)\]"
            r"\[(?:['\"])?([a-zA-Z_][a-zA-Z0-9_]*)(?:['\"])?\]$"
        )

        for key, value in request.data.items():
            guest_match = guest_pattern.match(key)
            if guest_match:
                index = int(guest_match.group(1))
                field = guest_match.group(2)
                if field in {"photo", "identity_photo"}:
                    if key in request.FILES:
                        identity_photos[index] = request.FILES[key]
                    continue
                nested_guests.setdefault(index, {})[field] = value
                continue

            payment_match = payment_pattern.match(key)
            if payment_match:
                nested_payment[payment_match.group(1)] = value
                continue

            preference_match = room_preference_pattern.match(key)
            if preference_match:
                index = int(preference_match.group(1))
                field = preference_match.group(2)
                nested_rooms.setdefault(index, {}).setdefault("preferences", {})[field] = value
                continue

            room_match = room_pattern.match(key)
            if room_match:
                index = int(room_match.group(1))
                field = room_match.group(2)
                if field in {"preferences", "meal_plan_ids", "physical_room_ids"} and isinstance(value, str):
                    try:
                        value = json.loads(value)
                    except (TypeError, ValueError):
                        raise ValidationError({key: "Must be valid JSON."})
                nested_rooms.setdefault(index, {})[field] = value
                continue

            invoice_amount_match = invoice_amount_pattern.match(key)
            if invoice_amount_match:
                if _is_repeated_indexed_invoice_adjustment(request.data, key):
                    continue
                category = invoice_amount_match.group(1)
                index = int(invoice_amount_match.group(2))
                field = invoice_amount_match.group(3)
                nested_invoice_adjustments[category].setdefault(index, {})[field] = value
                continue

            invoice_rule_match = invoice_rule_pattern.match(key)
            if invoice_rule_match:
                category = invoice_rule_match.group(1)
                field = invoice_rule_match.group(2)
                nested_invoice_adjustments.setdefault(category, {})[field] = value

        if nested_guests:
            indexes = sorted(nested_guests)
            if indexes != list(range(len(indexes))):
                raise ValidationError({"guests": "Guest indexes must start at 0 and be consecutive."})
            data["guests"] = [nested_guests[index] for index in indexes]
        if nested_payment:
            data["payment"] = nested_payment
        if nested_rooms:
            indexes = sorted(nested_rooms)
            if indexes != list(range(len(indexes))):
                raise ValidationError({"rooms": "Room indexes must start at 0 and be consecutive."})
            data["rooms"] = [nested_rooms[index] for index in indexes]

        has_nested_invoice_adjustments = any(
            nested_invoice_adjustments.get(category)
            for category in ("charges", "taxes", "discount", "adjustment")
        )
        if has_nested_invoice_adjustments:
            normalized_adjustments = {}
            for category in ("charges", "taxes"):
                indexed = nested_invoice_adjustments[category]
                indexes = sorted(indexed)
                if indexes != list(range(len(indexes))):
                    raise ValidationError({
                        f"invoice_adjustments.{category}": (
                            f"{category.title()} indexes must start at 0 and be consecutive."
                        )
                    })
                normalized_adjustments[category] = [indexed[index] for index in indexes]
            for category in ("discount", "adjustment"):
                if nested_invoice_adjustments.get(category):
                    normalized_adjustments[category] = nested_invoice_adjustments[category]
            data["invoice_adjustments"] = normalized_adjustments

        for field in ("guests", "payment", "rooms", "invoice_adjustments"):
            raw_value = data.get(field)
            if isinstance(raw_value, str):
                try:
                    data[field] = json.loads(raw_value)
                except (TypeError, ValueError):
                    raise ValidationError({field: "Must be valid JSON when using multipart/form-data."})

        scoped_business_id = getattr(request, "booking_core_business_id", None)
        if not data.get("core_business_id") and scoped_business_id:
            data["core_business_id"] = scoped_business_id

        for index, room_data in enumerate(data.get("rooms") or []):
            physical_room_id = room_data.pop("physical_room_id", None)
            if physical_room_id:
                room_data.setdefault("physical_room_ids", [physical_room_id])
                room_data.setdefault("quantity", 1)
                physical_room = PhysicalRoom.objects.select_related("room_type", "hotel").filter(
                    id=physical_room_id,
                    is_active=True,
                ).first()
                if not physical_room:
                    raise ValidationError({f"rooms[{index}][physical_room_id]": "Physical room not found."})
                if scoped_business_id and physical_room.hotel.core_business_id != scoped_business_id:
                    raise ValidationError({
                        f"rooms[{index}][physical_room_id]": "Physical room does not belong to this business."
                    })
                room_data.setdefault("core_room_type_id", physical_room.room_type.core_room_type_id)

        if any(
            "adults" in room_data or "children" in room_data
            for room_data in data.get("rooms") or []
        ):
            # Some PMS clients send summary guest counts at booking level as
            # well as the authoritative allocation for each selected room.
            data.pop("adults", None)
            data.pop("children", None)

        return data, identity_photos

    @transaction.atomic
    def post(self, request):
        data, identity_photos = self._multipart_data(request)
        serializer = AdminReservationCreateSerializer(data=data)
        serializer.is_valid(raise_exception=True)
        booking = create_admin_reservation(
            serializer.validated_data,
            idempotency_key=request.headers.get("Idempotency-Key"),
            core_business_id=getattr(request, "booking_core_business_id", None),
        )
        _record_booking_room_assignments(
            booking, request, PhysicalRoomActionHistory.Action.RESERVED,
        )
        guests = list(booking.guests.order_by("id"))
        guest_data = serializer.validated_data.get("guests") or []
        for index, photo in identity_photos.items():
            if index >= len(guests):
                raise ValidationError({f"guest[{index}][photo]": "Guest index does not exist."})
            identity = guest_data[index]
            GuestIdentityDocument.objects.create(
                guest=guests[index],
                document_type=GuestIdentityDocument.DocumentType.IDENTITY_PHOTO,
                document_number=(
                    identity.get("identity_number")
                    or identity.get("nrc_number")
                    or identity.get("passport_number")
                    or ""
                ),
                file=photo,
            )
        return success(
            {
                "booking": BookingSerializer(booking, context={"request": request}).data,
                "verification": _check_in_readiness(booking),
                "payment_summary": _payment_summary(booking),
                "next_action": {
                    "type": "complete_check_in",
                    "url": f"/api/v1/admin/bookings/{booking.id}/check-in-form/",
                },
            },
            status_code=status.HTTP_201_CREATED,
            status=status.HTTP_201_CREATED,
        )
