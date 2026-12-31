from datetime import date, datetime, timedelta
from decimal import Decimal
from io import StringIO
import json
import uuid
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework.exceptions import ValidationError
from rest_framework_simplejwt.backends import TokenBackend

from booking.models import AddOn, AddOnTemplate, AddOnTemplateRequest, Booking, BookingRoom, CoreIntegrationEvent, DailyInventory, DailyRate, Guest, GuestIdentityDocument, Hotel, Invoice, InvoiceLine, MealPlan, OTABookingFollowUp, OTABookingNotification, OTAInventoryClosure, OTARemittance, OTARevenueLedger, Payment, PhysicalRoom, PhysicalRoomActionHistory, PhysicalRoomBlock, RatePlan, RatePeriod, RoomAssignment, RoomType, RoomTypeMealPlan
from booking.integrations.core import CoreIntegrationError, sync_business_from_core
from booking.booking_services.invoice_charges import calculate_invoice_charges
from booking.serializers import BookingRoomSerializer, InvoiceSerializer, PublicHotelSerializer
from booking.services import apply_check_in_invoice_adjustments, auto_assign_physical_rooms_for_booking, auto_cancel_no_show_reservations, availability_for_hotel, cancel_booking, create_admin_reservation, create_booking, create_invoice, create_walk_in_booking, ensure_daily_inventory_for_room_type, estimate_booking, record_payment, refund_payment, refund_quote, restore_paid_room_type_count_no_show_booking, sync_guest_profile
from booking.remittance_services import sync_payment_ledger


class BookingServiceTests(TestCase):
    def setUp(self):
        self.hotel = Hotel.objects.create(
            core_business_id=77,
            name="Boston Properties",
            package=Hotel.Package.OTA_PMS,
            inventory_mode=Hotel.InventoryMode.PHYSICAL_ROOM,
        )
        self.room_type = RoomType.objects.create(
            hotel=self.hotel,
            core_room_type_id=301,
            name="Double Room",
            room_price_setup=True,
            local_mmk_price=Decimal("80000"),
            max_adults=2,
            max_children=1,
            max_occupancy=3,
            default_inventory=3,
            room_type_count_inventory=3,
            core_snapshot={
                "extra_bed_available": True,
                "extra_bed_quantity": 1,
            },
        )
        self.rate_plan = RatePlan.objects.create(
            room_type=self.room_type,
            code="local-standard",
            name="Local Standard",
            guest_market=RatePlan.GuestMarket.LOCAL,
            currency="MMK",
            default_price=Decimal("80000"),
            breakfast_included=True,
        )
        self.check_in = date.today() + timedelta(days=10)
        self.check_out = self.check_in + timedelta(days=2)

    def payload(self):
        return {
            "core_business_id": self.hotel.core_business_id,
            "check_in": self.check_in,
            "check_out": self.check_out,
            "contact_name": "Myo Myo",
            "contact_phone": "09112233445",
            "guest_market": "local",
            "rooms": [{
                "core_room_type_id": self.room_type.core_room_type_id,
                "rate_plan_id": self.rate_plan.id,
                "quantity": 2,
                "adults": 4,
                "children": 0,
                "extra_beds": 1,
            }],
        }

    @override_settings(BOOKING_ADMIN_API_KEY="test-admin-key")
    def test_expired_trial_error_has_machine_readable_error_type(self):
        self.hotel.access_snapshot = {
            "trial": {
                "is_active": False,
                "ends_at": (timezone.now() - timedelta(days=1)).isoformat(),
            },
        }
        self.hotel.save(update_fields=["access_snapshot"])

        response = self.client.patch(
            "/api/v1/admin/ota-rooms/selection/",
            {"inventory_mode": Hotel.InventoryMode.ROOM_TYPE_COUNT},
            format="json",
            HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
            HTTP_X_BOOKING_BUSINESS_ID=str(self.hotel.core_business_id),
        )

        self.assertEqual(response.status_code, 403, response.data)
        self.assertEqual(response.data["error_type"], "trial_expired")
        self.assertEqual(response.data["error"], [
            "Your Direct Booking trial has expired. "
            "Subscribe to continue using hotel actions."
        ])

    @override_settings(BOOKING_ADMIN_API_KEY="test-admin-key")
    def test_other_permission_errors_have_null_error_type(self):
        response = self.client.get(
            "/api/v1/admin/ota-rooms/selection/",
            HTTP_X_BOOKING_ADMIN_KEY="wrong-key",
            HTTP_X_BOOKING_BUSINESS_ID=str(self.hotel.core_business_id),
        )

        self.assertEqual(response.status_code, 403, response.data)
        self.assertIsNone(response.data["error_type"])

    @override_settings(BOOKING_ADMIN_API_KEY="test-admin-key")
    def test_active_trial_keeps_free_package_and_allows_admin_inventory(self):
        self.hotel.package = Hotel.Package.FREE
        self.hotel.access_snapshot = {
            "package": Hotel.Package.FREE,
            "effective_package": Hotel.Package.OTA_PMS,
            "trial": {
                "is_active": True,
                "ends_at": (timezone.now() + timedelta(days=30)).isoformat(),
            },
            "public_booking_enabled": False,
        }
        self.hotel.save(update_fields=["package", "access_snapshot"])

        response = self.client.get(
            "/api/v1/admin/ota-rooms/selection/",
            HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
            HTTP_X_BOOKING_BUSINESS_ID=str(self.hotel.core_business_id),
        )

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(
            response.data["data"]["direct_booking_package"],
            Hotel.Package.FREE,
        )
        self.assertFalse(self.hotel.public_booking_enabled)

    def test_active_trial_allows_pms_reservation_but_blocks_public_booking(self):
        self.hotel.package = Hotel.Package.FREE
        self.hotel.access_snapshot = {
            "package": Hotel.Package.FREE,
            "trial": {
                "is_active": True,
                "ends_at": (timezone.now() + timedelta(days=30)).isoformat(),
            },
            "public_booking_enabled": False,
        }
        self.hotel.save(update_fields=["package", "access_snapshot"])

        pms_payload = self.payload()
        pms_payload["source"] = Booking.Source.PMS
        booking, created = create_booking(pms_payload)

        self.assertTrue(created)
        self.assertEqual(booking.source, Booking.Source.PMS)

        ota_payload = self.payload()
        ota_payload["contact_phone"] = "09999999999"
        with self.assertRaisesMessage(
            ValidationError,
            "Online booking is unavailable for trial hotels.",
        ):
            create_booking(ota_payload)

    def test_core_sync_does_not_store_trial_effective_package_as_subscription(self):
        class TrialCoreClient:
            @staticmethod
            def provisioning_bundle(core_business_id):
                return {
                    "business": {
                        "id": core_business_id,
                        "name": "Trial Hotel",
                        "status": True,
                    },
                    "access": {
                        "package": Hotel.Package.FREE,
                        "effective_package": Hotel.Package.OTA_PMS,
                        "effective_features": {
                            "room_catalog": True,
                            "room_assignment": True,
                        },
                        "trial": {
                            "is_active": True,
                            "ends_at": (
                                timezone.now() + timedelta(days=30)
                            ).isoformat(),
                        },
                        "public_booking_enabled": False,
                    },
                    "room_types": [],
                    "physical_rooms": [],
                }

        synced = sync_business_from_core(9090, client=TrialCoreClient())
        hotel = Hotel.objects.get(id=synced["hotel_id"])

        self.assertEqual(hotel.package, Hotel.Package.FREE)
        self.assertTrue(hotel.direct_booking_trial_active)
        self.assertTrue(hotel.features["room_assignment"])

    def test_ota_only_availability_uses_room_type_count_without_physical_rooms(self):
        self.hotel.package = Hotel.Package.OTA
        self.hotel.inventory_mode = Hotel.InventoryMode.ROOM_TYPE_COUNT
        self.hotel.save(update_fields=["package", "inventory_mode"])
        self.room_type.default_inventory = 4
        self.room_type.room_type_count_inventory = 4
        self.room_type.save(update_fields=[
            "default_inventory", "room_type_count_inventory",
        ])
        ensure_daily_inventory_for_room_type(
            self.room_type,
            start_date=self.check_in,
            days=1,
        )

        available = availability_for_hotel(
            self.hotel, self.check_in, self.check_out, adults=2,
        )

        self.assertEqual(available[0]["available_rooms"], 4)
        self.assertFalse(PhysicalRoom.objects.filter(room_type=self.room_type).exists())

    def test_ota_only_confirmed_booking_does_not_assign_physical_rooms(self):
        self.hotel.package = Hotel.Package.OTA
        self.hotel.inventory_mode = Hotel.InventoryMode.ROOM_TYPE_COUNT
        self.hotel.save(update_fields=["package", "inventory_mode"])
        headers = {
            "HTTP_X_BOOKING_ADMIN_KEY": "test-admin-key",
            "HTTP_X_BOOKING_BUSINESS_ID": str(self.hotel.core_business_id),
        }
        booking, _ = create_booking(self.payload())
        self.assertEqual(
            booking.inventory_mode,
            Hotel.InventoryMode.ROOM_TYPE_COUNT,
        )
        booking.status = Booking.Status.CONFIRMED
        booking.save(update_fields=["status"])

        assignments = auto_assign_physical_rooms_for_booking(booking)

        self.assertEqual(assignments, [])
        self.assertFalse(RoomAssignment.objects.filter(booking_room__booking=booking).exists())

    @override_settings(BOOKING_ADMIN_API_KEY="test-admin-key")
    def test_ota_pms_notification_list_includes_assigned_physical_rooms(self):
        booking, _ = create_booking(self.payload())
        booking.status = Booking.Status.CONFIRMED
        booking.save(update_fields=["status", "updated_at"])
        booking_room = booking.rooms.get()
        physical_room = PhysicalRoom.objects.create(
            hotel=self.hotel,
            room_type=self.room_type,
            core_physical_room_id=8801,
            room_number="801",
            floor="8",
            building="Main Building",
        )
        assignment = RoomAssignment.objects.create(
            booking_room=booking_room,
            physical_room=physical_room,
        )
        OTABookingNotification.objects.create(
            hotel=self.hotel,
            booking=booking,
            event_type=OTABookingNotification.EventType.NEW,
            body=f"New: {booking.booking_code}",
            payload={
                "booking_id": str(booking.id),
                "rooms": [{
                    "room_type_id": self.room_type.id,
                    "room_type_name": self.room_type.name,
                    "quantity": booking_room.quantity,
                }],
            },
        )
        pending_booking = Booking.objects.create(
            reference="OTA-PENDING-NOTIFICATION",
            hotel=self.hotel,
            status=Booking.Status.PENDING_PAYMENT,
            source=Booking.Source.OTA,
            inventory_mode=self.hotel.inventory_mode,
            check_in=self.check_in,
            check_out=self.check_out,
            contact_name="Pending Guest",
            contact_phone="091111111",
        )
        OTABookingNotification.objects.create(
            hotel=self.hotel,
            booking=pending_booking,
            event_type=OTABookingNotification.EventType.NEW,
            body=f"Pending: {pending_booking.booking_code}",
            payload={"booking_id": str(pending_booking.id)},
        )

        response = self.client.get(
            "/api/v1/admin/ota-notifications/",
            HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
            HTTP_X_BOOKING_BUSINESS_ID=str(self.hotel.core_business_id),
        )

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["data"]["count"], 1)
        notification_payload = response.data["data"]["results"][0]
        self.assertEqual(notification_payload["hotel_id"], self.hotel.id)
        self.assertEqual(
            notification_payload["business_id"],
            self.hotel.core_business_id,
        )
        room_payload = notification_payload["payload_data"]["rooms"][0]
        self.assertEqual(room_payload["booking_room_id"], booking_room.id)
        self.assertEqual(room_payload["physical_rooms"], [{
            "assignment_id": assignment.id,
            "id": physical_room.id,
            "core_physical_room_id": physical_room.core_physical_room_id,
            "room_number": "801",
            "floor": "8",
            "building": "Main Building",
            "status": PhysicalRoom.Status.VACANT,
            "assigned_at": assignment.assigned_at.isoformat(),
        }])

    @override_settings(BOOKING_ADMIN_API_KEY="test-admin-key")
    def test_first_count_mode_switch_does_not_copy_physical_inventory(self):
        headers = {
            "HTTP_X_BOOKING_ADMIN_KEY": "test-admin-key",
            "HTTP_X_BOOKING_BUSINESS_ID": str(self.hotel.core_business_id),
        }
        PhysicalRoom.objects.create(
            hotel=self.hotel,
            room_type=self.room_type,
            core_physical_room_id=9899,
            room_number="899",
            ota_enabled=True,
        )
        self.room_type.default_inventory = 9
        self.room_type.room_type_count_inventory = 9
        self.room_type.room_type_count_configured = False
        self.room_type.save(update_fields=[
            "default_inventory",
            "room_type_count_inventory",
            "room_type_count_configured",
        ])

        first_switch = self.client.patch(
            "/api/v1/admin/ota-rooms/selection/",
            {"inventory_mode": Hotel.InventoryMode.ROOM_TYPE_COUNT},
            format="json",
            **headers,
        )
        self.assertEqual(first_switch.status_code, 200, first_switch.data)
        self.assertEqual(first_switch.data["data"]["total_rooms"], 1)
        self.assertEqual(first_switch.data["data"]["total_ota_rooms"], 0)
        self.assertEqual(
            first_switch.data["data"]["room_types"][0]["total_rooms"],
            1,
        )
        self.assertEqual(
            first_switch.data["data"]["room_types"][0]["total_ota_rooms"],
            0,
        )

        configured = self.client.put(
            "/api/v1/admin/ota-rooms/selection/",
            {"room_types": [{
                "room_type_id": self.room_type.id,
                "total_rooms": 4,
            }]},
            format="json",
            **headers,
        )
        self.assertEqual(configured.status_code, 200, configured.data)
        self.room_type.refresh_from_db()
        self.assertTrue(self.room_type.room_type_count_configured)

        self.client.patch(
            "/api/v1/admin/ota-rooms/selection/",
            {"inventory_mode": Hotel.InventoryMode.PHYSICAL_ROOM},
            format="json",
            **headers,
        )
        switched_back = self.client.patch(
            "/api/v1/admin/ota-rooms/selection/",
            {"inventory_mode": Hotel.InventoryMode.ROOM_TYPE_COUNT},
            format="json",
            **headers,
        )
        self.assertEqual(switched_back.data["data"]["total_rooms"], 1)
        self.assertEqual(switched_back.data["data"]["total_ota_rooms"], 4)

    @override_settings(BOOKING_ADMIN_API_KEY="test-admin-key")
    def test_ota_only_inventory_endpoint_uses_room_type_counts_and_has_no_assignments(self):
        self.hotel.package = Hotel.Package.OTA
        self.hotel.inventory_mode = Hotel.InventoryMode.ROOM_TYPE_COUNT
        self.hotel.save(update_fields=["package", "inventory_mode"])
        headers = {
            "HTTP_X_BOOKING_ADMIN_KEY": "test-admin-key",
            "HTTP_X_BOOKING_BUSINESS_ID": str(self.hotel.core_business_id),
        }

        updated = self.client.put(
            "/api/v1/admin/ota-rooms/selection/",
            json.dumps({
                "room_types": [{"room_type_id": self.room_type.id, "total_rooms": 7}],
            }),
            content_type="application/json",
            **headers,
        )

        self.assertEqual(updated.status_code, 200, updated.data)
        self.room_type.refresh_from_db()
        self.assertEqual(self.room_type.default_inventory, 7)
        self.assertEqual(self.room_type.room_type_count_inventory, 7)
        payload = updated.data["data"]
        self.assertEqual(payload["inventory_mode"], "room_type_count")
        self.assertFalse(payload["assignment_required"])
        self.assertEqual(payload["total_rooms"], 7)
        self.assertEqual(payload["total_ota_rooms"], 7)
        self.assertEqual(payload["today_available_ota_rooms"], 7)
        self.assertEqual(payload["total_booking_count"], 0)
        self.assertEqual(payload["room_types"][0]["total_rooms"], 7)
        self.assertEqual(payload["room_types"][0]["physical_rooms"], [])

        booking, _ = create_booking(self.payload())
        booking.status = Booking.Status.CONFIRMED
        booking.save(update_fields=["status", "updated_at"])
        today_inventory = DailyInventory.objects.get(
            room_type=self.room_type,
            stay_date=timezone.localdate(),
        )
        # Simulate a stale/shared total left by physical-room mode. Selection
        # totals for room_type_count must only use room_type_count_inventory.
        today_inventory.total_rooms = 99
        today_inventory.closed_rooms = 2
        today_inventory.save(update_fields=["total_rooms", "closed_rooms"])
        listed = self.client.get("/api/v1/admin/ota-rooms/selection/", **headers)
        self.assertEqual(listed.status_code, 200, listed.data)
        self.assertEqual(listed.data["data"]["total_rooms"], 7)
        self.assertEqual(listed.data["data"]["total_ota_rooms"], 7)
        self.assertEqual(listed.data["data"]["today_available_ota_rooms"], 5)
        self.assertEqual(listed.data["data"]["total_booking_count"], 1)
        records = listed.data["data"]["room_types"][0]["ota_records"]
        self.assertEqual(records[0]["booking_id"], str(booking.id))
        self.assertIsNone(records[0]["assignment_id"])
        self.assertEqual(records[0]["physical_room_ids"], [])
        self.assertEqual(records[0]["room_numbers"], [])

        ota_records = self.client.get("/api/v1/admin/ota-records/", **headers)
        self.assertEqual(ota_records.status_code, 200, ota_records.data)
        ota_record_data = ota_records.data["data"]
        self.assertEqual(ota_record_data["inventory_mode"], "room_type_count")
        self.assertEqual(ota_record_data["count"], 1)
        ota_record = ota_record_data["rooms"][0]
        self.assertEqual(ota_record["booking_id"], str(booking.id))
        self.assertEqual(ota_record["room_type"]["id"], self.room_type.id)
        self.assertEqual(ota_record["quantity"], 2)
        self.assertIsNone(ota_record["assignment_id"])
        self.assertIsNone(ota_record["physical_room_id"])

        physical_room = PhysicalRoom.objects.create(
            hotel=self.hotel,
            room_type=self.room_type,
            core_physical_room_id=9901,
            room_number="901",
            ota_enabled=True,
        )
        switched = self.client.patch(
            "/api/v1/admin/ota-rooms/selection/",
            {"inventory_mode": Hotel.InventoryMode.PHYSICAL_ROOM},
            format="json",
            **headers,
        )
        self.assertEqual(switched.status_code, 200, switched.data)
        self.assertEqual(
            switched.data["data"]["inventory_mode"],
            Hotel.InventoryMode.PHYSICAL_ROOM,
        )
        self.assertEqual(switched.data["data"]["total_rooms"], 1)
        self.assertEqual(switched.data["data"]["total_ota_rooms"], 1)
        self.assertEqual(switched.data["data"]["total_booking_count"], 0)
        self.room_type.refresh_from_db()
        self.assertEqual(self.room_type.default_inventory, 1)
        self.assertEqual(self.room_type.room_type_count_inventory, 7)
        physical_records = self.client.get("/api/v1/admin/ota-records/", **headers)
        self.assertEqual(physical_records.data["data"]["count"], 0)

        physical_payload = self.payload()
        physical_payload["rooms"][0].update({
            "quantity": 1,
            "adults": 2,
            "extra_beds": 0,
        })
        physical_booking, _ = create_booking(physical_payload)
        physical_booking.status = Booking.Status.CONFIRMED
        physical_booking.save(update_fields=["status", "updated_at"])
        self.assertEqual(
            physical_booking.inventory_mode,
            Hotel.InventoryMode.PHYSICAL_ROOM,
        )
        assignment = RoomAssignment.objects.create(
            booking_room=physical_booking.rooms.get(),
            physical_room=physical_room,
        )
        assigned_records = self.client.get("/api/v1/admin/ota-records/", **headers)
        self.assertEqual(assigned_records.data["data"]["count"], 1)
        self.assertEqual(
            assigned_records.data["data"]["rooms"][0]["booking_id"],
            str(physical_booking.id),
        )
        physical_selection = self.client.get(
            "/api/v1/admin/ota-rooms/selection/",
            **headers,
        )
        self.assertEqual(
            physical_selection.data["data"]["total_booking_count"],
            1,
        )

        switched_back = self.client.patch(
            "/api/v1/admin/ota-rooms/selection/",
            {"inventory_mode": Hotel.InventoryMode.ROOM_TYPE_COUNT},
            format="json",
            **headers,
        )
        self.assertEqual(switched_back.status_code, 200, switched_back.data)
        self.assertEqual(switched_back.data["data"]["total_rooms"], 1)
        self.assertEqual(switched_back.data["data"]["total_ota_rooms"], 7)
        self.assertEqual(switched_back.data["data"]["total_booking_count"], 1)
        self.room_type.refresh_from_db()
        self.assertEqual(self.room_type.default_inventory, 7)
        self.assertEqual(self.room_type.room_type_count_inventory, 7)
        count_records = self.client.get("/api/v1/admin/ota-records/", **headers)
        count_record = count_records.data["data"]["rooms"][0]
        self.assertEqual(count_record["unassigned_quantity"], 0)
        self.assertEqual(count_record["assignments"], [])
        self.assertIsNone(count_record["assignment_id"])

    @override_settings(BOOKING_ADMIN_API_KEY="test-admin-key")
    def test_ota_room_selection_total_excludes_canceled_and_expired_bookings(self):
        self.hotel.package = Hotel.Package.OTA
        self.hotel.inventory_mode = Hotel.InventoryMode.ROOM_TYPE_COUNT
        self.hotel.save(update_fields=["package", "inventory_mode"])
        headers = {
            "HTTP_X_BOOKING_ADMIN_KEY": "test-admin-key",
            "HTTP_X_BOOKING_BUSINESS_ID": str(self.hotel.core_business_id),
        }

        booking, _ = create_booking(self.payload())
        for booking_status in [Booking.Status.CANCELED, Booking.Status.EXPIRED]:
            booking.status = booking_status
            booking.save(update_fields=["status", "updated_at"])
            response = self.client.get(
                "/api/v1/admin/ota-rooms/selection/",
                **headers,
            )

            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(response.data["data"]["total_booking_count"], 0)

    @override_settings(BOOKING_ADMIN_API_KEY="test-admin-key")
    def test_count_mode_booked_rooms_defaults_to_all_non_terminal_records(self):
        self.hotel.package = Hotel.Package.OTA
        self.hotel.inventory_mode = Hotel.InventoryMode.ROOM_TYPE_COUNT
        self.hotel.save(update_fields=["package", "inventory_mode"])
        booking, _ = create_booking(self.payload())
        pending_response = self.client.get(
            "/api/v1/admin/ota-rooms/selection/",
            **headers,
        )
        pending_data = pending_response.data["data"]
        self.assertEqual(pending_data["total_booking_count"], 0)
        self.assertEqual(pending_data["room_types"][0]["booked_rooms"], 0)
        self.assertEqual(pending_data["room_types"][0]["ota_records"], [])

        booking.status = Booking.Status.CHECKED_OUT
        booking.save(update_fields=["status", "updated_at"])

        response = self.client.get(
            "/api/v1/admin/ota-rooms/selection/",
            **headers,
        )

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(
            response.data["data"]["applied_timeline_status"],
            "all",
        )
        self.assertEqual(
            response.data["data"]["room_types"][0]["booked_rooms"],
            2,
        )

        for terminal_status in [Booking.Status.CANCELED, Booking.Status.EXPIRED]:
            booking.status = terminal_status
            booking.save(update_fields=["status", "updated_at"])
            terminal_response = self.client.get(
                "/api/v1/admin/ota-rooms/selection/",
                **headers,
            )
            self.assertEqual(
                terminal_response.data["data"]["room_types"][0]["booked_rooms"],
                0,
            )

    @override_settings(BOOKING_ADMIN_API_KEY="test-admin-key")
    def test_ota_only_scheduled_closure_keeps_booking_record_and_can_be_deleted(self):
        self.hotel.package = Hotel.Package.OTA
        self.hotel.inventory_mode = Hotel.InventoryMode.ROOM_TYPE_COUNT
        self.hotel.save(update_fields=["package", "inventory_mode"])
        self.room_type.default_inventory = 3
        self.room_type.room_type_count_inventory = 3
        self.room_type.save(update_fields=[
            "default_inventory", "room_type_count_inventory",
        ])
        ensure_daily_inventory_for_room_type(
            self.room_type,
            start_date=self.check_in,
            days=1,
        )
        booking, _ = create_booking(self.payload())
        headers = {
            "HTTP_X_BOOKING_ADMIN_KEY": "test-admin-key",
            "HTTP_X_BOOKING_BUSINESS_ID": str(self.hotel.core_business_id),
        }

        created = self.client.post(
            "/api/v1/admin/ota-inventory-closures/",
            json.dumps({
                "room_type": self.room_type.id,
                "start_date": str(self.check_in),
                "end_date": str(self.check_out - timedelta(days=1)),
                "rooms_to_close": 2,
                "close_all": False,
            }),
            content_type="application/json",
            **headers,
        )

        self.assertEqual(created.status_code, 201, created.data)
        inventory = DailyInventory.objects.get(
            room_type=self.room_type,
            stay_date=self.check_in,
        )
        self.assertEqual(inventory.held_rooms, 2)
        self.assertEqual(inventory.closed_rooms, 2)
        self.assertEqual(inventory.available_rooms, 0)
        self.assertTrue(Booking.objects.filter(pk=booking.pk).exists())

        closure_id = created.data["data"]["id"]
        deleted = self.client.delete(
            f"/api/v1/admin/ota-inventory-closures/{closure_id}/",
            **headers,
        )
        self.assertEqual(deleted.status_code, 204, deleted.data)
        inventory.refresh_from_db()
        self.assertEqual(inventory.closed_rooms, 0)
        self.assertEqual(inventory.available_rooms, 1)
        self.assertFalse(OTAInventoryClosure.objects.filter(pk=closure_id).exists())

    @override_settings(BOOKING_ADMIN_API_KEY="test-admin-key", BOOKING_INVENTORY_WINDOW_DAYS=30)
    def test_ota_only_close_now_stays_closed_until_manual_reopen(self):
        self.hotel.package = Hotel.Package.OTA
        self.hotel.inventory_mode = Hotel.InventoryMode.ROOM_TYPE_COUNT
        self.hotel.save(update_fields=["package", "inventory_mode"])
        self.room_type.default_inventory = 3
        self.room_type.room_type_count_inventory = 3
        self.room_type.save(update_fields=[
            "default_inventory", "room_type_count_inventory",
        ])
        ensure_daily_inventory_for_room_type(
            self.room_type,
            start_date=timezone.localdate(),
            days=30,
        )
        headers = {
            "HTTP_X_BOOKING_ADMIN_KEY": "test-admin-key",
            "HTTP_X_BOOKING_BUSINESS_ID": str(self.hotel.core_business_id),
        }

        created = self.client.post(
            "/api/v1/admin/ota-inventory-closures/",
            {
                "room_type": self.room_type.id,
                "closure_mode": "close_now",
                "rooms_to_close": 2,
                "close_all": False,
            },
            format="json",
            **headers,
        )

        self.assertEqual(created.status_code, 201, created.data)
        closure_id = created.data["data"]["id"]
        self.assertEqual(created.data["data"]["closure_mode"], "close_now")
        self.assertIsNone(created.data["data"]["end_date"])
        self.assertEqual(created.data["data"]["closed_room_count"], 2)
        today_inventory = DailyInventory.objects.get(
            room_type=self.room_type,
            stay_date=timezone.localdate(),
        )
        future_inventory = DailyInventory.objects.get(
            room_type=self.room_type,
            stay_date=timezone.localdate() + timedelta(days=20),
        )
        self.assertEqual(today_inventory.closed_rooms, 2)
        self.assertEqual(future_inventory.closed_rooms, 2)

        listed = self.client.get("/api/v1/admin/ota-rooms/selection/", **headers)
        condition = listed.data["data"]["room_types"][0]["close_conditions"][0]
        self.assertTrue(condition["is_close_now"])
        self.assertTrue(condition["can_reopen"])
        self.assertIsNone(condition["end_date"])

        reopened = self.client.post(
            f"/api/v1/admin/ota-inventory-closures/{closure_id}/reopen/",
            {},
            format="json",
            **headers,
        )
        self.assertEqual(reopened.status_code, 200, reopened.data)
        self.assertIsNotNone(reopened.data["data"]["reopened_at"])
        today_inventory.refresh_from_db()
        future_inventory.refresh_from_db()
        self.assertEqual(today_inventory.closed_rooms, 0)
        self.assertEqual(future_inventory.closed_rooms, 0)
        listed = self.client.get("/api/v1/admin/ota-rooms/selection/", **headers)
        self.assertEqual(
            listed.data["data"]["room_types"][0]["close_conditions"],
            [],
        )

    @override_settings(BOOKING_ADMIN_API_KEY="test-admin-key")
    def test_ota_closure_rejects_room_type_without_ota_rooms(self):
        self.hotel.package = Hotel.Package.OTA
        self.hotel.inventory_mode = Hotel.InventoryMode.ROOM_TYPE_COUNT
        self.hotel.save(update_fields=["package", "inventory_mode"])
        self.room_type.default_inventory = 0
        self.room_type.room_type_count_inventory = 0
        self.room_type.save(update_fields=[
            "default_inventory", "room_type_count_inventory",
        ])
        headers = {
            "HTTP_X_BOOKING_ADMIN_KEY": "test-admin-key",
            "HTTP_X_BOOKING_BUSINESS_ID": str(self.hotel.core_business_id),
        }

        response = self.client.post(
            "/api/v1/admin/ota-inventory-closures/",
            {
                "room_type": self.room_type.id,
                "closure_mode": "close_now",
                "close_all": True,
            },
            format="json",
            **headers,
        )

        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn("at least one ota room", str(response.data).lower())
        self.assertFalse(
            OTAInventoryClosure.objects.filter(room_type=self.room_type).exists()
        )

    @override_settings(BOOKING_ADMIN_API_KEY="test-admin-key", BOOKING_INVENTORY_WINDOW_DAYS=30)
    def test_ota_closure_rejects_duplicate_close_now_and_overlapping_schedules(self):
        self.hotel.package = Hotel.Package.OTA
        self.hotel.inventory_mode = Hotel.InventoryMode.ROOM_TYPE_COUNT
        self.hotel.save(update_fields=["package", "inventory_mode"])
        self.room_type.default_inventory = 10
        self.room_type.room_type_count_inventory = 10
        self.room_type.save(update_fields=[
            "default_inventory", "room_type_count_inventory",
        ])
        headers = {
            "HTTP_X_BOOKING_ADMIN_KEY": "test-admin-key",
            "HTTP_X_BOOKING_BUSINESS_ID": str(self.hotel.core_business_id),
        }
        url = "/api/v1/admin/ota-inventory-closures/"

        first_close_now = self.client.post(url, {
            "room_type": self.room_type.id,
            "closure_mode": "close_now",
            "rooms_to_close": 2,
        }, format="json", **headers)
        self.assertEqual(first_close_now.status_code, 201, first_close_now.data)
        duplicate_close_now = self.client.post(url, {
            "room_type": self.room_type.id,
            "closure_mode": "close_now",
            "rooms_to_close": 3,
        }, format="json", **headers)
        self.assertEqual(duplicate_close_now.status_code, 400, duplicate_close_now.data)
        self.assertIn("delete or reopen", str(duplicate_close_now.data).lower())

        today = timezone.localdate()
        first_schedule = self.client.post(url, {
            "room_type": self.room_type.id,
            "closure_mode": "scheduled",
            "start_date": str(today),
            "end_date": str(today + timedelta(days=5)),
            "rooms_to_close": 5,
        }, format="json", **headers)
        self.assertEqual(first_schedule.status_code, 201, first_schedule.data)
        overlapping_schedule = self.client.post(url, {
            "room_type": self.room_type.id,
            "closure_mode": "scheduled",
            "start_date": str(today + timedelta(days=3)),
            "end_date": str(today + timedelta(days=8)),
            "rooms_to_close": 3,
        }, format="json", **headers)
        self.assertEqual(overlapping_schedule.status_code, 400, overlapping_schedule.data)
        self.assertIn("overlaps", str(overlapping_schedule.data).lower())
        self.assertEqual(
            OTAInventoryClosure.objects.filter(room_type=self.room_type).count(),
            2,
        )

    @override_settings(BOOKING_ADMIN_API_KEY="test-admin-key", BOOKING_INVENTORY_WINDOW_DAYS=30)
    def test_close_now_and_schedule_use_highest_closed_count_not_sum(self):
        self.hotel.package = Hotel.Package.OTA
        self.hotel.inventory_mode = Hotel.InventoryMode.ROOM_TYPE_COUNT
        self.hotel.save(update_fields=["package", "inventory_mode"])
        self.room_type.default_inventory = 10
        self.room_type.room_type_count_inventory = 10
        self.room_type.save(update_fields=[
            "default_inventory", "room_type_count_inventory",
        ])
        today = timezone.localdate()
        ensure_daily_inventory_for_room_type(self.room_type, start_date=today, days=30)
        headers = {
            "HTTP_X_BOOKING_ADMIN_KEY": "test-admin-key",
            "HTTP_X_BOOKING_BUSINESS_ID": str(self.hotel.core_business_id),
        }
        url = "/api/v1/admin/ota-inventory-closures/"
        close_now = self.client.post(url, {
            "room_type": self.room_type.id,
            "closure_mode": "close_now",
            "rooms_to_close": 2,
        }, format="json", **headers)
        self.assertEqual(close_now.status_code, 201, close_now.data)
        scheduled = self.client.post(url, {
            "room_type": self.room_type.id,
            "closure_mode": "scheduled",
            "start_date": str(today),
            "end_date": str(today + timedelta(days=5)),
            "rooms_to_close": 5,
        }, format="json", **headers)
        self.assertEqual(scheduled.status_code, 201, scheduled.data)

        during_schedule = DailyInventory.objects.get(
            room_type=self.room_type, stay_date=today + timedelta(days=3),
        )
        after_schedule = DailyInventory.objects.get(
            room_type=self.room_type, stay_date=today + timedelta(days=6),
        )
        self.assertEqual(during_schedule.closed_rooms, 5)
        self.assertEqual(during_schedule.available_rooms, 5)
        self.assertEqual(after_schedule.closed_rooms, 2)
        self.assertEqual(after_schedule.available_rooms, 8)

    def test_create_booking_holds_each_night_and_calculates_total(self):
        booking, created = create_booking(self.payload(), "checkout-1")
        self.assertTrue(created)
        self.assertEqual(booking.status, Booking.Status.PENDING_PAYMENT)
        self.assertEqual(booking.grand_total, Decimal("320000"))
        self.assertEqual(list(DailyInventory.objects.values_list("held_rooms", flat=True)), [2, 2])

    def test_fixed_invoice_charge_calculation_bases_include_nights(self):
        snapshot = calculate_invoice_charges({
            "service_charges": [
                {
                    "title": "Booking Fee",
                    "mode": "fixed",
                    "value": "100",
                    "calculation_basis": "per_booking_per_night",
                },
                {
                    "title": "Guest Fee",
                    "mode": "fixed",
                    "value": "100",
                    "calculation_basis": "per_guest_per_night",
                },
                {
                    "title": "Room Fee",
                    "mode": "fixed",
                    "value": "100",
                    "calculation_basis": "per_room_per_night",
                },
            ],
            "taxes": [],
        }, Decimal("1000"), nights=3, guest_count=4, room_count=2)

        self.assertEqual(
            [Decimal(item["amount"]) for item in snapshot["service_charges"]],
            [Decimal("300"), Decimal("1200"), Decimal("600")],
        )
        self.assertEqual(
            [item["multiplier"] for item in snapshot["service_charges"]],
            [3, 12, 6],
        )

    def test_booking_fixed_guest_charge_uses_create_occupancy_not_guest_records(self):
        self.hotel.ota_invoice_charges = {
            "taxes": [],
            "service_charges": [{
                "title": "Guest Fee",
                "mode": "fixed",
                "value": "100",
                "calculation_basis": "per_guest_per_night",
            }],
        }
        self.hotel.save(update_fields=["ota_invoice_charges"])

        booking, _ = create_booking(self.payload())

        # The payload has four adults for two nights, while only the default
        # primary Guest record exists. Pricing must use the submitted occupancy.
        self.assertEqual(booking.guests.count(), 1)
        self.assertEqual(booking.service_charge_total, Decimal("800"))
        self.assertEqual(
            booking.invoice_charge_snapshot["service_charges"][0]["multiplier"],
            8,
        )

    def test_pms_booking_uses_pms_invoice_charges(self):
        self.hotel.pms_invoice_charges = {
            "taxes": [{"title": "VAT", "mode": "percentage", "value": "5.00"}],
            "service_charges": [{"title": "Service Charge", "mode": "percentage", "value": "10.00"}],
        }
        self.hotel.save(update_fields=["pms_invoice_charges"])
        payload = {**self.payload(), "source": "pms"}
        booking, _ = create_booking(payload)
        invoice = booking.invoices.get(invoice_type=Invoice.Type.ROOM_BOOKING)
        self.assertEqual(booking.source, Booking.Source.PMS)
        self.assertEqual(booking.service_charge_total, Decimal("32000"))
        self.assertEqual(booking.tax_total, Decimal("16000"))
        self.assertEqual(booking.grand_total, Decimal("368000"))
        self.assertEqual(invoice.subtotal, Decimal("352000"))
        self.assertEqual(invoice.total, Decimal("368000"))
        self.assertEqual(
            list(invoice.lines.filter(metadata__line_type="invoice_service_charge").values_list("description", "total")),
            [("Service Charge", Decimal("32000"))],
        )
        payment = record_payment(booking, {
            "invoice_id": invoice.id,
            "provider": Payment.Provider.CASH,
            "amount": booking.grand_total,
            "status": Payment.Status.PAID,
        }, auto_assign=False)
        self.assertEqual(payment.receipt_snapshot["invoice"]["tax_charges"][0]["title"], "VAT")

    def test_ota_initial_invoice_and_pms_service_invoice_use_separate_configs(self):
        self.hotel.ota_invoice_charges = {
            "taxes": [{"title": "OTA Tax", "mode": "included", "value": "0"}],
            "service_charges": [{"title": "OTA Service", "mode": "percentage", "value": "5"}],
        }
        self.hotel.pms_invoice_charges = {
            "taxes": [{"title": "PMS Tax", "mode": "percentage", "value": "5"}],
            "service_charges": [{"title": "PMS Service", "mode": "percentage", "value": "10"}],
        }
        self.hotel.save(update_fields=["ota_invoice_charges", "pms_invoice_charges"])

        booking, _ = create_booking(self.payload())
        ota_invoice = booking.invoices.get(invoice_type=Invoice.Type.ROOM_BOOKING)
        self.assertEqual(ota_invoice.charge_scope, Invoice.ChargeScope.OTA)
        self.assertEqual(ota_invoice.charge_snapshot["taxes"][0]["title"], "OTA Tax")
        self.assertEqual(ota_invoice.lines.get(metadata__line_type="invoice_service_charge").total, Decimal("16000"))

        pms_invoice = create_invoice(
            booking,
            Invoice.Type.EXTRA_SERVICE,
            [{"description": "Late checkout", "quantity": 1, "unit_price": "1000"}],
            charge_scope=Invoice.ChargeScope.PMS,
            apply_config=True,
        )
        self.assertEqual(pms_invoice.charge_snapshot["taxes"][0]["title"], "PMS Tax")
        self.assertEqual(pms_invoice.lines.get(metadata__line_type="invoice_service_charge").total, Decimal("100"))
        self.assertEqual(pms_invoice.tax_total, Decimal("50"))
        self.assertEqual(pms_invoice.total, Decimal("1150"))

    def test_booking_room_serializer_includes_rate_plan_object_from_snapshot(self):
        booking, _ = create_booking(self.payload())
        booking_room = booking.rooms.select_related("rate_plan").get()

        # A later catalog edit must not rewrite what the guest booked.
        self.rate_plan.name = "Renamed Live Plan"
        self.rate_plan.base_price = Decimal("999999")
        self.rate_plan.save(update_fields=["name", "base_price"])

        data = BookingRoomSerializer(booking_room).data

        self.assertEqual(data["rate_plan_id"], self.rate_plan.id)
        self.assertEqual(data["rate_plan"]["id"], self.rate_plan.id)
        self.assertEqual(data["rate_plan"]["name"], "Local Standard")
        self.assertEqual(data["rate_plan"]["base_price"], "80000.00")
        self.assertEqual(data["rate_plan"]["base_currency"], "MMK")

    def test_idempotency_returns_original_booking_without_second_hold(self):
        first, _ = create_booking(self.payload(), "same-key")
        second, created = create_booking(self.payload(), "same-key")
        self.assertFalse(created)
        self.assertEqual(first.id, second.id)
        self.assertEqual(list(DailyInventory.objects.values_list("held_rooms", flat=True)), [2, 2])

    def test_guest_profile_reuses_phone_enriches_email_and_splits_conflicts(self):
        first_payload = self.payload()
        first_payload["rooms"][0]["quantity"] = 1
        first_payload["rooms"][0]["adults"] = 1
        first_payload["guests"] = [{
            "name": "Phone Guest", "phone": "09 111-222-333", "is_primary": True,
        }]
        first, _ = create_booking(first_payload)
        first_profile = first.guests.get().profile

        second_payload = self.payload()
        second_payload["check_in"] = self.check_out + timedelta(days=1)
        second_payload["check_out"] = second_payload["check_in"] + timedelta(days=2)
        second_payload["rooms"][0]["quantity"] = 1
        second_payload["rooms"][0]["adults"] = 1
        second_payload["guests"] = [{
            "name": "Phone Guest",
            "phone": "09111222333",
            "email": "guest@example.com",
            "is_primary": True,
        }]
        second, _ = create_booking(second_payload)
        second_profile = second.guests.get().profile
        first_profile.refresh_from_db()

        self.assertEqual(second_profile.id, first_profile.id)
        self.assertEqual(first_profile.normalized_email, "guest@example.com")

        third_payload = self.payload()
        third_payload["check_in"] = second_payload["check_out"] + timedelta(days=1)
        third_payload["check_out"] = third_payload["check_in"] + timedelta(days=2)
        third_payload["rooms"][0]["quantity"] = 1
        third_payload["rooms"][0]["adults"] = 1
        third_payload["guests"] = [{
            "name": "Different Guest",
            "phone": "09111222333",
            "email": "different@example.com",
            "is_primary": True,
        }]
        third, _ = create_booking(third_payload)
        third_profile = third.guests.get().profile
        first_profile.refresh_from_db()

        self.assertNotEqual(third_profile.id, first_profile.id)
        self.assertTrue(first_profile.possible_duplicate)
        self.assertTrue(third_profile.possible_duplicate)

    def test_ota_auto_assignment_uses_lowest_available_room_number_first_fit(self):
        rooms = [
            PhysicalRoom.objects.create(
                hotel=self.hotel,
                room_type=self.room_type,
                room_number=str(number),
                ota_enabled=True,
                ota_sale_open=True,
            )
            for number in [1, 2, 3, 4]
        ]
        start = date.today() + timedelta(days=1)

        def create_confirmed_ota(reference, check_in, check_out):
            booking = Booking.objects.create(
                reference=reference,
                hotel=self.hotel,
                status=Booking.Status.CONFIRMED,
                source=Booking.Source.OTA,
                check_in=check_in,
                check_out=check_out,
                contact_name=reference,
                contact_phone="091111111",
            )
            BookingRoom.objects.create(
                booking=booking,
                room_type=self.room_type,
                rate_plan=self.rate_plan,
            )
            assignments = auto_assign_physical_rooms_for_booking(booking)
            self.assertEqual(len(assignments), 1)
            return assignments[0].physical_room

        for offset in range(4):
            assigned_room = create_confirmed_ota(
                f"OTA-SHORT-{offset}",
                start + timedelta(days=offset),
                start + timedelta(days=offset + 1),
            )
            self.assertEqual(assigned_room.id, rooms[0].id)

        long_stay_room = create_confirmed_ota(
            "OTA-LONG-STAY",
            start,
            start + timedelta(days=5),
        )
        self.assertEqual(long_stay_room.id, rooms[1].id)

    def test_ota_auto_assignment_excludes_closed_and_non_ota_rooms(self):
        PhysicalRoom.objects.create(
            hotel=self.hotel,
            room_type=self.room_type,
            room_number="1",
            ota_enabled=True,
            ota_sale_open=False,
        )
        PhysicalRoom.objects.create(
            hotel=self.hotel,
            room_type=self.room_type,
            room_number="2",
            ota_enabled=False,
            ota_sale_open=True,
        )
        PhysicalRoom.objects.create(
            hotel=self.hotel,
            room_type=self.room_type,
            room_number="2-CLEANING",
            status=PhysicalRoom.Status.CLEANING,
            ota_enabled=True,
            ota_sale_open=True,
        )
        expected = PhysicalRoom.objects.create(
            hotel=self.hotel,
            room_type=self.room_type,
            room_number="3",
            ota_enabled=True,
            ota_sale_open=True,
        )
        booking = Booking.objects.create(
            reference="OTA-ELIGIBLE-ROOM",
            hotel=self.hotel,
            status=Booking.Status.CONFIRMED,
            source=Booking.Source.OTA,
            check_in=date.today() + timedelta(days=1),
            check_out=date.today() + timedelta(days=2),
            contact_name="OTA Guest",
            contact_phone="091111111",
        )
        BookingRoom.objects.create(
            booking=booking,
            room_type=self.room_type,
            rate_plan=self.rate_plan,
        )

        assignments = auto_assign_physical_rooms_for_booking(booking)

        self.assertEqual(len(assignments), 1)
        self.assertEqual(assignments[0].physical_room_id, expected.id)

    def test_ota_auto_assignment_prefers_bed_standard_then_lowest_room_number(self):
        lower_non_matching = PhysicalRoom.objects.create(
            hotel=self.hotel,
            room_type=self.room_type,
            room_number="101",
            ota_enabled=True,
            ota_sale_open=True,
            core_snapshot={"beds": [{"bed_type": {"id": 1, "preference_standard": "twin_bed"}}]},
        )
        matching_higher = PhysicalRoom.objects.create(
            hotel=self.hotel,
            room_type=self.room_type,
            room_number="202",
            ota_enabled=True,
            ota_sale_open=True,
            core_snapshot={"beds": [{"bed_type": {"id": 2, "preference_standard": "large_bed"}}]},
        )
        matching_lower = PhysicalRoom.objects.create(
            hotel=self.hotel,
            room_type=self.room_type,
            room_number="201",
            ota_enabled=True,
            ota_sale_open=True,
            core_snapshot={"beds": [{"bed_type": {"id": 3, "preference_standard": "large_bed"}}]},
        )
        booking = Booking.objects.create(
            reference="OTA-LARGE-BED",
            hotel=self.hotel,
            status=Booking.Status.CONFIRMED,
            source=Booking.Source.OTA,
            check_in=date.today() + timedelta(days=1),
            check_out=date.today() + timedelta(days=2),
            contact_name="OTA Guest",
            contact_phone="091111111",
        )
        BookingRoom.objects.create(
            booking=booking,
            room_type=self.room_type,
            rate_plan=self.rate_plan,
            preference_snapshot={"requested": {"preference_standard": "large_bed"}},
        )

        assignments = auto_assign_physical_rooms_for_booking(booking)

        self.assertEqual(assignments[0].physical_room_id, matching_lower.id)
        self.assertNotEqual(assignments[0].physical_room_id, lower_non_matching.id)
        self.assertNotEqual(assignments[0].physical_room_id, matching_higher.id)

    def test_ota_bed_standard_falls_back_to_existing_lowest_room_number_order(self):
        expected = PhysicalRoom.objects.create(
            hotel=self.hotel,
            room_type=self.room_type,
            room_number="101",
            ota_enabled=True,
            ota_sale_open=True,
            core_snapshot={"beds": [{"bed_type": {"id": 1, "preference_standard": "twin_bed"}}]},
        )
        PhysicalRoom.objects.create(
            hotel=self.hotel,
            room_type=self.room_type,
            room_number="102",
            ota_enabled=True,
            ota_sale_open=True,
            core_snapshot={"beds": [{"bed_type": {"id": 2, "preference_standard": "twin_bed"}}]},
        )
        booking = Booking.objects.create(
            reference="OTA-LARGE-BED-FALLBACK",
            hotel=self.hotel,
            status=Booking.Status.CONFIRMED,
            source=Booking.Source.OTA,
            check_in=date.today() + timedelta(days=1),
            check_out=date.today() + timedelta(days=2),
            contact_name="OTA Guest",
            contact_phone="091111111",
        )
        BookingRoom.objects.create(
            booking=booking,
            room_type=self.room_type,
            rate_plan=self.rate_plan,
            preference_snapshot={"requested": {"preference_standard": "large_bed"}},
        )

        assignments = auto_assign_physical_rooms_for_booking(booking)

        self.assertEqual(assignments[0].physical_room_id, expected.id)

    def test_pms_walk_in_can_use_ota_disabled_room_in_ota_pms_hotel(self):
        self.hotel.package = Hotel.Package.OTA_PMS
        self.hotel.save(update_fields=["package"])
        room = PhysicalRoom.objects.create(
            hotel=self.hotel,
            room_type=self.room_type,
            room_number="PMS-WALK-IN",
            ota_enabled=False,
        )

        booking = create_walk_in_booking(
            {
                "physical_room_id": room.id,
                "rate_plan_id": self.rate_plan.id,
                "check_in": self.check_in,
                "check_out": self.check_out,
                "contact_name": "PMS Walk-in Guest",
                "contact_phone": "091111111",
                "guest_market": "local",
                "adults": 1,
                "children": 0,
                "guests": [{"name": "PMS Walk-in Guest", "is_primary": True}],
            },
            core_business_id=self.hotel.core_business_id,
            check_in_immediately=False,
        )

        self.assertEqual(booking.status, Booking.Status.CONFIRMED)
        self.assertTrue(RoomAssignment.objects.filter(
            booking_room__booking=booking,
            physical_room=room,
        ).exists())
        self.assertTrue(all(
            total == 1
            for total in DailyInventory.objects.filter(
                room_type=self.room_type,
                stay_date__gte=self.check_in,
                stay_date__lt=self.check_out,
            ).values_list("total_rooms", flat=True)
        ))

    def test_room_type_count_ota_closure_does_not_block_pms_walk_in(self):
        self.hotel.package = Hotel.Package.OTA_PMS
        self.hotel.inventory_mode = Hotel.InventoryMode.ROOM_TYPE_COUNT
        self.hotel.save(update_fields=["package", "inventory_mode"])
        self.room_type.room_type_count_inventory = 3
        self.room_type.room_type_count_configured = True
        self.room_type.save(update_fields=[
            "room_type_count_inventory",
            "room_type_count_configured",
        ])
        room = PhysicalRoom.objects.create(
            hotel=self.hotel,
            room_type=self.room_type,
            room_number="PMS-ISOLATED",
            ota_enabled=False,
        )
        OTAInventoryClosure.objects.create(
            room_type=self.room_type,
            closure_mode=OTAInventoryClosure.ClosureMode.SCHEDULED,
            start_date=self.check_in,
            end_date=self.check_out - timedelta(days=1),
            close_all=True,
        )
        ensure_daily_inventory_for_room_type(
            self.room_type,
            start_date=self.check_in,
            days=(self.check_out - self.check_in).days - 1,
        )

        booking = create_walk_in_booking(
            {
                "physical_room_id": room.id,
                "rate_plan_id": self.rate_plan.id,
                "check_in": self.check_in,
                "check_out": self.check_out,
                "contact_name": "PMS Isolated Guest",
                "contact_phone": "091111111",
                "guest_market": "local",
                "adults": 1,
                "children": 0,
                "guests": [{"name": "PMS Isolated Guest", "is_primary": True}],
            },
            core_business_id=self.hotel.core_business_id,
            check_in_immediately=False,
        )

        self.assertEqual(booking.source, Booking.Source.PMS)
        self.assertEqual(booking.status, Booking.Status.CONFIRMED)
        inventory = DailyInventory.objects.get(
            room_type=self.room_type,
            stay_date=self.check_in,
        )
        self.assertEqual(inventory.closed_rooms, 3)
        self.assertEqual(inventory.held_rooms, 0)
        self.assertEqual(inventory.reserved_rooms, 0)

    def test_pms_on_call_reservation_can_use_ota_disabled_room(self):
        self.hotel.package = Hotel.Package.OTA_PMS
        self.hotel.save(update_fields=["package"])
        room = PhysicalRoom.objects.create(
            hotel=self.hotel,
            room_type=self.room_type,
            room_number="PMS-ON-CALL",
            ota_enabled=False,
        )
        booking = create_admin_reservation(
            {
                "core_business_id": self.hotel.core_business_id,
                "source": Booking.Source.PMS,
                "source_name": "Hotel hotline",
                "check_in": self.check_in,
                "check_out": self.check_out,
                "contact_name": "On-call Guest",
                "contact_phone": "092222222",
                "guest_market": "local",
                "rooms": [{
                    "core_room_type_id": self.room_type.core_room_type_id,
                    "rate_plan_id": self.rate_plan.id,
                    "quantity": 1,
                    "adults": 1,
                    "children": 0,
                    "extra_beds": 0,
                    "physical_room_ids": [room.id],
                }],
                "guests": [{"name": "On-call Guest", "is_primary": True}],
                "add_ons": [],
            },
            core_business_id=self.hotel.core_business_id,
        )

        self.assertEqual(booking.status, Booking.Status.CONFIRMED)
        self.assertTrue(RoomAssignment.objects.filter(
            booking_room__booking=booking,
            physical_room=room,
        ).exists())

    def test_paid_payment_commits_inventory(self):
        room_801 = PhysicalRoom.objects.create(hotel=self.hotel, room_type=self.room_type, room_number="801", floor="8")
        room_g01 = PhysicalRoom.objects.create(hotel=self.hotel, room_type=self.room_type, room_number="G01", floor="G")
        PhysicalRoom.objects.create(hotel=self.hotel, room_type=self.room_type, room_number="101", floor="1")
        booking, _ = create_booking(self.payload())
        record_payment(booking, {"provider": "mmqr", "amount": booking.grand_total, "status": Payment.Status.PAID})
        booking.refresh_from_db()
        self.assertEqual(booking.status, Booking.Status.CONFIRMED)
        self.assertEqual(list(DailyInventory.objects.values_list("held_rooms", flat=True)), [0, 0])
        self.assertEqual(list(DailyInventory.objects.values_list("reserved_rooms", flat=True)), [2, 2])
        assigned_room_numbers = list(
            RoomAssignment.objects.filter(booking_room__booking=booking)
            .order_by("assigned_at")
            .values_list("physical_room__room_number", flat=True)
        )
        self.assertEqual(assigned_room_numbers, ["G01", "101"])
        reservation_events = PhysicalRoomActionHistory.objects.filter(
            booking=booking,
            action=PhysicalRoomActionHistory.Action.RESERVED,
        )
        self.assertEqual(reservation_events.count(), 2)
        self.assertTrue(all(event.actor_type == "guest" for event in reservation_events))
        room_801.refresh_from_db()
        self.assertEqual(room_801.status, PhysicalRoom.Status.VACANT)

    def test_walk_in_booking_checks_in_immediately_and_occupies_room(self):
        physical_room = PhysicalRoom.objects.create(
            hotel=self.hotel,
            room_type=self.room_type,
            room_number="803",
            floor="8",
        )

        booking = create_walk_in_booking(
            {
                "physical_room_id": physical_room.id,
                "check_in": self.check_in,
                "check_out": self.check_in + timedelta(days=1),
                "contact_name": "Walk In Guest",
                "contact_phone": "09123456789",
                "guest_market": RatePlan.GuestMarket.LOCAL,
                "adults": 2,
                "children": 0,
                "payment": {
                    "provider": Payment.Provider.CASH,
                    "status": Payment.Status.PAID,
                },
            },
            core_business_id=self.hotel.core_business_id,
        )

        booking.refresh_from_db()
        physical_room.refresh_from_db()
        self.assertEqual(booking.status, Booking.Status.CHECKED_IN)
        self.assertEqual(booking.source, Booking.Source.PMS)
        self.assertEqual(booking.amount_paid, booking.grand_total)
        self.assertEqual(physical_room.status, PhysicalRoom.Status.OCCUPIED)
        self.assertTrue(
            RoomAssignment.objects.filter(
                booking_room__booking=booking,
                physical_room=physical_room,
                released_at__isnull=True,
            ).exists()
        )
        inventory = DailyInventory.objects.get(room_type=self.room_type, stay_date=self.check_in)
        self.assertEqual(inventory.held_rooms, 0)
        self.assertEqual(inventory.reserved_rooms, 1)

    def test_payment_auto_assigns_preferred_room_before_lower_floor_fallback(self):
        self.room_type.core_snapshot = {
            "allow_guest_bed_preference": True,
            "beds": [
                {
                    "bed_type": {"id": 1, "name": "King Bed"},
                    "quantity": 1,
                    "is_guest_selectable": True,
                    "is_guaranteed": True,
                    "extra_base_price": 0,
                }
            ],
        }
        self.room_type.save(update_fields=["core_snapshot"])
        room_802 = PhysicalRoom.objects.create(
            hotel=self.hotel,
            room_type=self.room_type,
            room_number="101",
            floor="1",
            core_snapshot={"beds": [{"bed_type": {"id": 2, "name": "Queen Bed"}}]},
        )
        preferred_room = PhysicalRoom.objects.create(
            hotel=self.hotel,
            room_type=self.room_type,
            room_number="801",
            floor="8",
            core_snapshot={"beds": [{"bed_type": {"id": 1, "name": "King Bed"}}]},
        )
        payload = self.payload()
        payload["rooms"][0]["quantity"] = 1
        payload["rooms"][0]["adults"] = 2
        payload["rooms"][0]["extra_beds"] = 0
        payload["rooms"][0]["preferences"] = {"core_bed_type_id": 1}

        booking, _ = create_booking(payload)
        record_payment(booking, {"provider": "cash", "amount": booking.grand_total, "status": Payment.Status.PAID})

        assignment = RoomAssignment.objects.get(booking_room__booking=booking)
        self.assertEqual(assignment.physical_room_id, preferred_room.id)

    def test_guaranteed_core_option_is_treated_as_soft_preference(self):
        self.room_type.core_snapshot = {
            "allow_guest_bed_preference": True,
            "beds": [{
                "bed_type": {"id": 1, "name": "King Bed"},
                "quantity": 1,
                "is_guest_selectable": True,
                "is_guaranteed": True,
                "extra_base_price": 0,
            }],
        }
        self.room_type.save(update_fields=["core_snapshot"])
        PhysicalRoom.objects.create(
            hotel=self.hotel,
            room_type=self.room_type,
            room_number="101",
            core_snapshot={"beds": [{"bed_type": {"id": 1, "name": "King Bed"}}]},
        )
        PhysicalRoom.objects.create(
            hotel=self.hotel,
            room_type=self.room_type,
            room_number="102",
            core_snapshot={"beds": [{"bed_type": {"id": 2, "name": "Queen Bed"}}]},
        )
        payload = self.payload()
        payload["rooms"][0].update({
            "quantity": 2,
            "adults": 2,
            "extra_beds": 0,
            "preferences": {"core_bed_type_id": 1},
        })

        booking, _ = create_booking(payload)
        booking_room = booking.rooms.get()
        self.assertFalse(booking_room.preference_snapshot["has_guaranteed_constraints"])
        self.assertEqual(booking_room.preference_snapshot["guaranteed_constraints"], {})
        self.assertFalse(booking_room.preference_snapshot["selected"]["bed"]["is_guaranteed"])

        record_payment(booking, {
            "provider": "cash",
            "amount": booking.grand_total,
            "status": Payment.Status.PAID,
        })
        self.assertEqual(booking_room.assignments.count(), 2)

    def test_cancel_pending_booking_returns_held_inventory(self):
        booking, _ = create_booking(self.payload())
        cancel_booking(booking)
        booking.refresh_from_db()
        self.assertEqual(booking.status, Booking.Status.CANCELED)
        self.assertEqual(list(DailyInventory.objects.values_list("held_rooms", flat=True)), [0, 0])

    def test_auto_cancel_no_show_releases_assignment_without_room_history(self):
        room = PhysicalRoom.objects.create(
            hotel=self.hotel,
            room_type=self.room_type,
            room_number="NO-SHOW-1",
        )
        booking, _ = create_booking(self.payload())
        record_payment(booking, {
            "provider": "cash",
            "amount": booking.grand_total,
            "status": Payment.Status.PAID,
        })
        booking.refresh_from_db()
        assignment = RoomAssignment.objects.create(
            booking_room=booking.rooms.first(),
            physical_room=room,
        )
        room.status = PhysicalRoom.Status.OCCUPIED
        room.save(update_fields=["status"])
        history_count_before_cancel = PhysicalRoomActionHistory.objects.filter(
            physical_room=room,
        ).count()

        canceled_count = auto_cancel_no_show_reservations(as_of=booking.check_in + timedelta(days=1))

        booking.refresh_from_db()
        assignment.refresh_from_db()
        room.refresh_from_db()
        self.assertEqual(canceled_count, 1)
        self.assertEqual(booking.status, Booking.Status.CANCELED)
        self.assertIsNotNone(assignment.released_at)
        self.assertEqual(room.status, PhysicalRoom.Status.VACANT)
        self.assertEqual(
            PhysicalRoomActionHistory.objects.filter(physical_room=room).count(),
            history_count_before_cancel,
        )

    def test_auto_cancel_no_show_does_not_cancel_today_arrival(self):
        booking, _ = create_booking(self.payload())
        record_payment(booking, {
            "provider": "cash",
            "amount": booking.grand_total,
            "status": Payment.Status.PAID,
        })

        canceled_count = auto_cancel_no_show_reservations(as_of=booking.check_in)

        booking.refresh_from_db()
        self.assertEqual(canceled_count, 0)
        self.assertEqual(booking.status, Booking.Status.CONFIRMED)

    def test_auto_cancel_no_show_skips_ota_only_hotel_without_pms_check_in(self):
        self.hotel.package = Hotel.Package.OTA
        self.hotel.inventory_mode = Hotel.InventoryMode.PHYSICAL_ROOM
        self.hotel.save(update_fields=["package", "inventory_mode"])
        booking, _ = create_booking(self.payload())
        record_payment(booking, {
            "provider": "cash",
            "amount": booking.grand_total,
            "status": Payment.Status.PAID,
        })

        canceled_count = auto_cancel_no_show_reservations(
            as_of=booking.check_in + timedelta(days=1),
        )

        booking.refresh_from_db()
        self.assertEqual(canceled_count, 0)
        self.assertEqual(booking.status, Booking.Status.CONFIRMED)

    def test_auto_cancel_no_show_skips_room_type_count_for_any_package(self):
        for index, package in enumerate([
            Hotel.Package.OTA,
            Hotel.Package.PMS,
            Hotel.Package.OTA_PMS,
        ]):
            with self.subTest(package=package):
                self.hotel.package = package
                self.hotel.inventory_mode = Hotel.InventoryMode.ROOM_TYPE_COUNT
                self.hotel.save(update_fields=["package", "inventory_mode"])

                payload = self.payload()
                payload["check_in"] += timedelta(days=index * 3)
                payload["check_out"] += timedelta(days=index * 3)
                booking, _ = create_booking(payload)
                record_payment(booking, {
                    "provider": "cash",
                    "amount": booking.grand_total,
                    "status": Payment.Status.PAID,
                })
                self.assertEqual(
                    booking.inventory_mode,
                    Hotel.InventoryMode.ROOM_TYPE_COUNT,
                )

                canceled_count = auto_cancel_no_show_reservations(
                    as_of=booking.check_in + timedelta(days=1),
                )

                booking.refresh_from_db()
                self.assertEqual(canceled_count, 0)
                self.assertEqual(booking.status, Booking.Status.CONFIRMED)

    def test_restore_paid_canceled_room_type_count_booking_to_confirmed(self):
        self.hotel.inventory_mode = Hotel.InventoryMode.ROOM_TYPE_COUNT
        self.hotel.save(update_fields=["inventory_mode"])
        booking, _ = create_booking(self.payload())
        record_payment(booking, {
            "provider": "cash",
            "amount": booking.grand_total,
            "status": Payment.Status.PAID,
        })
        cancel_booking(booking)
        booking.refresh_from_db()
        self.assertEqual(booking.status, Booking.Status.CANCELED)

        restored = restore_paid_room_type_count_no_show_booking(
            booking,
            as_of=booking.check_in + timedelta(days=1),
        )

        restored.refresh_from_db()
        self.assertEqual(restored.status, Booking.Status.CONFIRMED)

    def test_extra_bed_is_priced_for_each_night(self):
        self.room_type.extra_bed_local_mmk_price = Decimal("30000")
        self.room_type.save(update_fields=["extra_bed_local_mmk_price"])
        booking, _ = create_booking(self.payload())
        self.assertEqual(booking.grand_total, Decimal("380000"))

    def test_selected_paid_meal_plan_is_priced_for_each_room_night(self):
        meal_plan = MealPlan.objects.create(
            hotel=self.hotel,
            core_meal_plan_id=401,
            name="Breakfast",
            included_meals=["breakfast"],
            local_base_price=Decimal("20000"),
            foreign_base_price=Decimal("30000"),
        )
        link = RoomTypeMealPlan.objects.create(
            room_type=self.room_type,
            meal_plan=meal_plan,
            is_included=False,
            is_default=False,
            is_guest_selectable=True,
        )
        payload = self.payload()
        payload["rooms"][0]["meal_plan_link_id"] = link.id

        booking, _ = create_booking(payload)

        booking_room = booking.rooms.get()
        self.assertEqual(booking.grand_total, Decimal("400000"))
        self.assertEqual(booking_room.meal_plan_link_id, link.id)
        self.assertEqual(booking_room.meal_plan_total, Decimal("80000"))
        self.assertEqual(booking_room.meal_plan_snapshot["name"], "Breakfast")
        self.assertEqual(list(booking_room.nights.values_list("meal_plan_total", flat=True)), [Decimal("40000"), Decimal("40000")])

    def test_direct_meal_plan_is_priced_without_room_type_link(self):
        meal_plan = MealPlan.objects.create(
            hotel=self.hotel,
            core_meal_plan_id=402,
            name="Half Board Package",
            plan_type=MealPlan.PlanType.PACKAGE,
            included_meals=["breakfast", "dinner"],
            local_base_price=Decimal("50000"),
            foreign_base_price=Decimal("70000"),
        )
        payload = self.payload()
        payload["rooms"][0]["meal_plan_id"] = meal_plan.id

        booking, _ = create_booking(payload)

        booking_room = booking.rooms.get()
        invoice = booking.invoices.get(invoice_type=Invoice.Type.ROOM_BOOKING)
        meal_plan_line = invoice.lines.get(metadata__line_type="meal_plan")
        self.assertEqual(booking.grand_total, Decimal("520000"))
        self.assertIsNone(booking_room.meal_plan_link_id)
        self.assertEqual(booking_room.meal_plan_total, Decimal("200000"))
        self.assertEqual(booking_room.meal_plan_snapshot["meal_plan_id"], meal_plan.id)
        self.assertEqual(booking_room.meal_plan_snapshot["plan_type"], MealPlan.PlanType.PACKAGE)
        self.assertEqual(meal_plan_line.total, Decimal("200000"))
        self.assertEqual(
            meal_plan_line.description,
            "Half Board Package x 2 x 2 Nights",
        )
        self.assertEqual(meal_plan_line.quantity, Decimal("2"))

    def test_foreign_meal_plan_effective_price_matches_estimate_and_create(self):
        foreign_rate = RatePlan.objects.create(
            room_type=self.room_type,
            code="foreign-standard",
            name="Foreign Standard",
            guest_market=RatePlan.GuestMarket.FOREIGN,
            currency="MMK",
            default_price=Decimal("80000"),
        )
        meal_plan = MealPlan.objects.create(
            hotel=self.hotel,
            core_meal_plan_id=459,
            name="Foreign Dinner",
            plan_type=MealPlan.PlanType.SINGLE,
            local_base_price=Decimal("20000"),
            foreign_base_price=Decimal("25000"),
            local_usd_display_price=Decimal("8"),
            foreign_usd_display_price=Decimal("10"),
        )
        payload = self.payload()
        payload["guest_market"] = RatePlan.GuestMarket.FOREIGN
        payload["rooms"][0]["rate_plan_id"] = foreign_rate.id
        payload["rooms"][0]["meal_plan_ids"] = [meal_plan.id]

        estimate = estimate_booking(payload)
        booking, _ = create_booking(payload)
        booking_room = booking.rooms.get()
        meal_line = booking.invoices.get(
            invoice_type=Invoice.Type.ROOM_BOOKING,
        ).lines.get(metadata__line_type="meal_plan")

        self.assertEqual(estimate["rooms"][0]["meal_plan_total"], Decimal("100000"))
        self.assertEqual(booking_room.meal_plan_total, Decimal("100000"))
        self.assertEqual(booking_room.meal_plan_snapshot["base_price"], "25000.00")
        self.assertEqual(booking_room.meal_plan_snapshot["usd_display_price"], "10.00")
        self.assertEqual(meal_line.total, Decimal("100000"))

    def test_multiple_meal_plans_create_separate_invoice_lines(self):
        breakfast = MealPlan.objects.create(
            hotel=self.hotel,
            core_meal_plan_id=460,
            name="Breakfast Package",
            plan_type=MealPlan.PlanType.PACKAGE,
            local_base_price=Decimal("20000"),
        )
        dinner = MealPlan.objects.create(
            hotel=self.hotel,
            core_meal_plan_id=461,
            name="Dinner Package",
            plan_type=MealPlan.PlanType.PACKAGE,
            local_base_price=Decimal("30000"),
        )
        payload = self.payload()
        payload["rooms"][0]["meal_plan_ids"] = [breakfast.id, dinner.id]

        estimate = estimate_booking(payload)
        booking, _ = create_booking(payload)

        booking_room = booking.rooms.get()
        meal_plan_lines = booking.invoices.get(
            invoice_type=Invoice.Type.ROOM_BOOKING,
        ).lines.filter(metadata__line_type="meal_plan").order_by("description")
        self.assertEqual(booking.grand_total, Decimal("520000"))
        self.assertEqual(estimate["rooms"][0]["meal_plan_total"], Decimal("200000"))
        self.assertEqual(len(estimate["rooms"][0]["meal_plans"]), 2)
        self.assertEqual(len(booking_room.meal_plan_snapshots), 2)
        serialized_room = BookingRoomSerializer(booking_room).data
        self.assertEqual(
            serialized_room["meal_plan_ids"],
            [breakfast.id, dinner.id],
        )
        self.assertEqual(
            [item["name"] for item in serialized_room["meal_plans"]],
            ["Breakfast Package", "Dinner Package"],
        )
        self.assertEqual(meal_plan_lines.count(), 2)
        self.assertEqual(
            list(meal_plan_lines.values_list("total", flat=True)),
            [Decimal("80000"), Decimal("120000")],
        )
        groups = InvoiceSerializer(
            booking.invoices.get(invoice_type=Invoice.Type.ROOM_BOOKING)
        ).data["charge_groups"]
        self.assertEqual(len(groups["room_charges"]["lines"]), 1)
        self.assertEqual(groups["room_charges"]["total"], Decimal("320000.00"))
        self.assertEqual(
            groups["room_charges"]["lines"][0]["title"],
            "Double Room",
        )
        self.assertEqual(
            groups["room_charges"]["lines"][0]["description"],
            "2 x 2 Nights x MMK 80,000",
        )
        self.assertEqual(len(groups["additional_charges"]["lines"]), 2)
        self.assertEqual(groups["additional_charges"]["total"], Decimal("200000.00"))
        self.assertEqual(groups["charges_total"], Decimal("520000.00"))

    def test_duplicate_multiple_meal_plan_ids_are_rejected(self):
        meal_plan = MealPlan.objects.create(
            hotel=self.hotel,
            core_meal_plan_id=462,
            name="Duplicate Package",
            plan_type=MealPlan.PlanType.PACKAGE,
        )
        payload = self.payload()
        payload["rooms"][0]["meal_plan_ids"] = [meal_plan.id, meal_plan.id]

        with self.assertRaises(ValidationError):
            create_booking(payload)

    def test_selected_custom_breakfast_uses_local_price_and_is_snapshotted(self):
        MealPlan.objects.create(
            hotel=self.hotel,
            core_meal_plan_id=450,
            name="Default Breakfast",
            included_meals=["breakfast"],
            local_base_price=Decimal("10000"),
            foreign_base_price=Decimal("20000"),
            is_default_for_room_type_breakfast=True,
        )
        self.room_type.breakfast_plan_type = RoomType.BreakfastPlanType.CUSTOM_PRICE
        self.room_type.breakfast_custom_local_base_price = Decimal("12000")
        self.room_type.breakfast_custom_local_usd_display_price = Decimal("3")
        self.room_type.breakfast_custom_foreign_base_price = Decimal("25000")
        self.room_type.breakfast_custom_foreign_usd_display_price = Decimal("6")
        self.room_type.save()
        payload = self.payload()
        payload["rooms"][0]["breakfast_selected"] = True

        booking, _ = create_booking(payload)

        booking_room = booking.rooms.get()
        self.assertEqual(booking.grand_total, Decimal("416000"))
        self.assertEqual(booking_room.breakfast_total, Decimal("96000"))
        self.assertEqual(booking_room.breakfast_snapshot["type"], "custom_price")
        self.assertEqual(booking_room.breakfast_snapshot["base_price"], "12000.00")
        self.assertEqual(
            list(booking_room.nights.values_list("breakfast_total", flat=True)),
            [Decimal("48000"), Decimal("48000")],
        )

    def test_breakfast_invoice_quantity_follows_adult_quantity(self):
        self.room_type.breakfast_plan_type = RoomType.BreakfastPlanType.CUSTOM_PRICE
        self.room_type.breakfast_custom_local_base_price = Decimal("12000")
        self.room_type.save(update_fields=[
            "breakfast_plan_type", "breakfast_custom_local_base_price",
        ])
        payload = self.payload()
        payload["rooms"][0].update({"quantity": 3, "breakfast_selected": True})

        booking, _ = create_booking(payload)
        breakfast_line = booking.invoices.get(
            invoice_type=Invoice.Type.ROOM_BOOKING,
        ).lines.get(metadata__line_type="breakfast")

        self.assertEqual(breakfast_line.description, "Breakfast x 4 x 2 Nights")
        self.assertEqual(breakfast_line.quantity, Decimal("4"))
        self.assertEqual(breakfast_line.unit_price, Decimal("24000"))
        self.assertEqual(breakfast_line.total, Decimal("96000"))

    def test_room_type_breakfast_invoice_uses_full_breakfast_label(self):
        MealPlan.objects.create(
            hotel=self.hotel,
            core_meal_plan_id=9876,
            name="BF",
            is_default_for_room_type_breakfast=True,
            local_base_price=Decimal("12000"),
        )
        self.room_type.breakfast_plan_type = RoomType.BreakfastPlanType.HOTEL_DEFAULT_PRICE
        self.room_type.save(update_fields=["breakfast_plan_type"])
        payload = self.payload()
        payload["rooms"][0]["breakfast_selected"] = True

        booking, _ = create_booking(payload)
        breakfast_line = booking.invoices.get(
            invoice_type=Invoice.Type.ROOM_BOOKING,
        ).lines.get(metadata__line_type="breakfast")

        self.assertEqual(breakfast_line.description, "Breakfast x 4 x 2 Nights")

    def test_initial_invoice_splits_room_extra_bed_meal_plan_and_breakfast_lines(self):
        self.room_type.extra_bed_local_mmk_price = Decimal("30000")
        self.room_type.save(update_fields=["extra_bed_local_mmk_price"])
        meal_plan = MealPlan.objects.create(
            hotel=self.hotel,
            core_meal_plan_id=451,
            name="Dinner Plan",
            included_meals=["dinner"],
            local_base_price=Decimal("20000"),
            foreign_base_price=Decimal("30000"),
        )
        link = RoomTypeMealPlan.objects.create(
            room_type=self.room_type,
            meal_plan=meal_plan,
            is_included=False,
            is_guest_selectable=True,
        )
        self.room_type.breakfast_plan_type = RoomType.BreakfastPlanType.CUSTOM_PRICE
        self.room_type.breakfast_custom_local_base_price = Decimal("12000")
        self.room_type.save(update_fields=[
            "breakfast_plan_type",
            "breakfast_custom_local_base_price",
        ])
        payload = self.payload()
        payload["rooms"][0].update({
            "meal_plan_link_id": link.id,
            "breakfast_selected": True,
        })

        booking, _ = create_booking(payload)

        invoice = booking.invoices.get(invoice_type=Invoice.Type.ROOM_BOOKING)
        lines = {line.metadata["line_type"]: line for line in invoice.lines.all()}
        self.assertEqual(set(lines), {"room", "extra_bed", "meal_plan", "breakfast"})
        self.assertEqual(lines["room"].total, Decimal("320000"))
        self.assertEqual(lines["extra_bed"].total, Decimal("60000"))
        self.assertEqual(lines["meal_plan"].total, Decimal("80000"))
        self.assertEqual(lines["breakfast"].total, Decimal("96000"))
        self.assertEqual(lines["room"].description, "Double Room x 2 x 2 Nights")
        self.assertEqual(
            lines["extra_bed"].description,
            "Extra Bed for Double Room x 1 x 2 Nights",
        )
        self.assertEqual(
            lines["meal_plan"].description,
            "Dinner Plan x 2 x 2 Nights",
        )
        self.assertEqual(
            lines["breakfast"].description,
            "Breakfast x 4 x 2 Nights",
        )
        self.assertEqual(lines["meal_plan"].quantity, Decimal("2"))
        self.assertEqual(lines["breakfast"].quantity, Decimal("4"))
        self.assertEqual(invoice.total, booking.grand_total)

    def test_initial_invoice_groups_separate_booking_rooms_with_the_same_room_type(self):
        payload = self.payload()
        payload["rooms"] = [
            {
                "core_room_type_id": self.room_type.core_room_type_id,
                "rate_plan_id": self.rate_plan.id,
                "quantity": 1,
                "adults": 2,
                "children": 0,
                "extra_beds": 0,
            },
            {
                "core_room_type_id": self.room_type.core_room_type_id,
                "rate_plan_id": self.rate_plan.id,
                "quantity": 1,
                "adults": 2,
                "children": 0,
                "extra_beds": 0,
            },
        ]

        booking, _ = create_booking(payload)

        invoice = booking.invoices.get(invoice_type=Invoice.Type.ROOM_BOOKING)
        room_lines = invoice.lines.filter(metadata__line_type="room")
        self.assertEqual(room_lines.count(), 1)
        room_line = room_lines.get()
        self.assertEqual(room_line.description, "Double Room x 2 x 2 Nights")
        self.assertEqual(len(room_line.metadata["booking_room_ids"]), 2)

    def test_room_type_default_meal_plan_is_not_auto_attached(self):
        meal_plan = MealPlan.objects.create(
            hotel=self.hotel,
            core_meal_plan_id=402,
            name="Breakfast Included",
            included_meals=["breakfast"],
            local_base_price=Decimal("20000"),
            foreign_base_price=Decimal("30000"),
        )
        RoomTypeMealPlan.objects.create(
            room_type=self.room_type,
            meal_plan=meal_plan,
            is_included=True,
            is_default=True,
            is_guest_selectable=True,
        )

        booking, _ = create_booking(self.payload())

        booking_room = booking.rooms.get()
        self.assertEqual(booking.grand_total, Decimal("320000"))
        self.assertIsNone(booking_room.meal_plan_link_id)
        self.assertEqual(booking_room.meal_plan_total, Decimal("0"))
        self.assertEqual(booking_room.meal_plan_snapshot, {})
        self.assertEqual(booking_room.meal_plan_snapshots, [])
        invoice = booking.invoices.get(invoice_type=Invoice.Type.ROOM_BOOKING)
        self.assertFalse(invoice.lines.filter(metadata__line_type="meal_plan").exists())

    def test_deposit_confirms_and_refund_updates_paid_balance(self):
        self.rate_plan.cancellation_policy = {"type": "free_full_refund"}
        self.rate_plan.save(update_fields=["cancellation_policy"])
        booking, _ = create_booking(self.payload())
        payment = record_payment(booking, {"provider": "cash", "amount": Decimal("50000"), "status": Payment.Status.PAID})
        booking.refresh_from_db()
        self.assertEqual(booking.status, Booking.Status.CONFIRMED)
        refund_payment(payment, Decimal("20000"), "refund-1")
        booking.refresh_from_db()
        payment.refresh_from_db()
        self.assertEqual(booking.amount_paid, Decimal("30000"))
        self.assertEqual(payment.status, Payment.Status.PARTIALLY_REFUNDED)

    def test_one_invoice_accepts_deposit_and_balance_as_separate_receipts(self):
        booking, _ = create_booking(self.payload())
        invoice = booking.invoices.get(invoice_type=Invoice.Type.ROOM_BOOKING)

        deposit = record_payment(booking, {
            "invoice_id": invoice.id,
            "payment_type": Payment.Type.DEPOSIT,
            "provider": Payment.Provider.CASH,
            "amount": Decimal("50000"),
            "status": Payment.Status.PAID,
        })
        invoice.refresh_from_db()
        self.assertEqual(invoice.status, Invoice.Status.PARTIALLY_PAID)
        self.assertEqual(invoice.balance, Decimal("270000"))

        balance = record_payment(booking, {
            "invoice_id": invoice.id,
            "payment_type": Payment.Type.BALANCE,
            "provider": Payment.Provider.MMQR,
            "amount": invoice.balance,
            "status": Payment.Status.PAID,
        })
        invoice.refresh_from_db()
        self.assertEqual(invoice.status, Invoice.Status.PAID)
        self.assertEqual(invoice.balance, Decimal("0"))
        self.assertEqual(invoice.receipts.count(), 2)
        self.assertEqual(deposit.invoice_number, invoice.invoice_number)
        self.assertEqual(balance.invoice_number, invoice.invoice_number)
        self.assertNotEqual(deposit.receipt_number, balance.receipt_number)

    def test_new_charge_creates_separate_invoice_with_own_tax_and_discount(self):
        booking, _ = create_booking(self.payload())
        initial_invoice = booking.invoices.get(invoice_type=Invoice.Type.ROOM_BOOKING)

        extra_invoice = create_invoice(
            booking,
            Invoice.Type.EXTRA_SERVICE,
            [{"description": "Airport transfer", "quantity": 1, "unit_price": Decimal("30000")}],
            tax_total=Decimal("1500"),
            discount_total=Decimal("500"),
            add_to_booking_total=True,
        )

        booking.refresh_from_db()
        self.assertNotEqual(initial_invoice.invoice_number, extra_invoice.invoice_number)
        self.assertEqual(extra_invoice.subtotal, Decimal("30000"))
        self.assertEqual(extra_invoice.total, Decimal("31000"))
        self.assertEqual(booking.invoices.count(), 2)
        self.assertEqual(booking.grand_total, Decimal("351000"))

    def test_refund_quote_uses_less_than_and_highest_more_than_rule(self):
        self.rate_plan.cancellation_policy = {
            "type": "partial_refund",
            "less_than_rule": {"hours_before_check_in": 24, "refund_percent": 0},
            "more_than_rules": [
                {"hours_before_check_in": 24, "refund_percent": 50},
                {"hours_before_check_in": 72, "refund_percent": 100},
            ],
            "description": "Refunds return to the original payment method.",
        }
        self.rate_plan.save(update_fields=["cancellation_policy"])
        booking, _ = create_booking(self.payload())
        record_payment(booking, {"provider": "cash", "amount": booking.grand_total, "status": Payment.Status.PAID})
        check_in_at = timezone.make_aware(datetime.combine(self.check_in, self.hotel.check_in_time or datetime.min.time()))

        within_24 = refund_quote(booking, at=check_in_at - timedelta(hours=12))
        between_24_and_72 = refund_quote(booking, at=check_in_at - timedelta(hours=48))
        over_72 = refund_quote(booking, at=check_in_at - timedelta(hours=96))

        self.assertEqual(within_24["rooms"][0]["refund_percent"], Decimal("0"))
        self.assertEqual(between_24_and_72["rooms"][0]["refund_percent"], Decimal("50"))
        self.assertEqual(over_72["rooms"][0]["refund_percent"], Decimal("100"))
        self.assertEqual(between_24_and_72["refundable_remaining"], Decimal("160000.00"))
        self.assertEqual(
            between_24_and_72["rooms"][0]["description"],
            "Refunds return to the original payment method.",
        )

    def test_effective_rate_period_and_daily_override_price_each_stay_date(self):
        RatePeriod.objects.create(
            rate_plan=self.rate_plan,
            name="High Season",
            start_date=self.check_in,
            end_date=self.check_out - timedelta(days=1),
            price=Decimal("120000"),
        )
        DailyRate.objects.create(
            rate_plan=self.rate_plan,
            stay_date=self.check_in + timedelta(days=1),
            price=Decimal("150000"),
        )
        available = availability_for_hotel(self.hotel, self.check_in, self.check_out, adults=2, guest_market="local")
        prices = available[0]["rate_plans"][0]["nightly_prices"]
        self.assertEqual([item["price"] for item in prices], [Decimal("120000"), Decimal("150000")])

        booking, _ = create_booking(self.payload())
        self.assertEqual(booking.grand_total, Decimal("540000"))

    def test_availability_uses_enough_rooms_and_orders_room_types_by_lowest_price(self):
        six_guest_room = RoomType.objects.create(
            hotel=self.hotel,
            core_room_type_id=302,
            name="Six Guest Room",
            room_price_setup=True,
            local_mmk_price=Decimal("90000"),
            max_adults=6,
            max_children=0,
            max_occupancy=6,
            default_inventory=1,
        )
        two_guest_room = RoomType.objects.create(
            hotel=self.hotel,
            core_room_type_id=303,
            name="Two Guest Room",
            room_price_setup=True,
            local_mmk_price=Decimal("70000"),
            max_adults=2,
            max_children=0,
            max_occupancy=2,
            default_inventory=3,
        )
        prices = {
            six_guest_room.id: Decimal("90000"),
            two_guest_room.id: Decimal("70000"),
        }
        for room_type in [six_guest_room, two_guest_room]:
            RatePlan.objects.create(
                room_type=room_type,
                code=f"local-{room_type.id}",
                name="Local Rate",
                guest_market=RatePlan.GuestMarket.LOCAL,
                default_price=prices[room_type.id],
            )
        for room_type, count, prefix in [
            (self.room_type, 3, "THREE"),
            (six_guest_room, 1, "SIX"),
            (two_guest_room, 3, "TWO"),
        ]:
            for number in range(1, count + 1):
                PhysicalRoom.objects.create(
                    hotel=self.hotel,
                    room_type=room_type,
                    room_number=f"{prefix}-{number}",
                    ota_enabled=True,
                    ota_sale_open=True,
                )

        available = availability_for_hotel(
            self.hotel, self.check_in, self.check_out, adults=6, children=0,
        )

        self.assertEqual(
            [item["max_occupancy"] for item in available],
            [2, 3, 6],
        )
        self.assertEqual(
            [item["required_room_quantity"] for item in available],
            [3, 2, 1],
        )
        self.assertTrue(all(item["occupancy_exact_match"] for item in available))

    def test_availability_hides_room_type_when_required_room_quantity_is_unavailable(self):
        self.room_type.default_inventory = 1
        self.room_type.save(update_fields=["default_inventory"])

        available = availability_for_hotel(
            self.hotel, self.check_in, self.check_out, adults=6, children=0,
        )

        self.assertEqual(available, [])

    def test_availability_excludes_cleaning_physical_rooms(self):
        PhysicalRoom.objects.create(
            hotel=self.hotel,
            room_type=self.room_type,
            room_number="AVAILABLE-1",
            ota_enabled=True,
            ota_sale_open=True,
        )
        PhysicalRoom.objects.create(
            hotel=self.hotel,
            room_type=self.room_type,
            room_number="CLEANING-1",
            status=PhysicalRoom.Status.CLEANING,
            ota_enabled=True,
            ota_sale_open=True,
        )

        available = availability_for_hotel(
            self.hotel,
            self.check_in,
            self.check_out,
            adults=2,
            children=0,
        )

        self.assertEqual(available[0]["available_rooms"], 1)

    def test_availability_uses_combined_capacity_across_hotel_room_types(self):
        self.room_type.default_inventory = 1
        self.room_type.save(update_fields=["default_inventory"])
        PhysicalRoom.objects.create(
            hotel=self.hotel,
            room_type=self.room_type,
            room_number="MIXED-THREE-1",
            ota_enabled=True,
            ota_sale_open=True,
        )
        second_room_type = RoomType.objects.create(
            hotel=self.hotel,
            core_room_type_id=304,
            name="Second Three Guest Room",
            room_price_setup=True,
            local_mmk_price=Decimal("80000"),
            max_adults=3,
            max_children=0,
            max_occupancy=3,
            default_inventory=1,
        )
        RatePlan.objects.create(
            room_type=second_room_type,
            code="local-second-three",
            name="Local Rate",
            guest_market=RatePlan.GuestMarket.LOCAL,
            default_price=Decimal("80000"),
        )
        PhysicalRoom.objects.create(
            hotel=self.hotel,
            room_type=second_room_type,
            room_number="MIXED-THREE-2",
            ota_enabled=True,
            ota_sale_open=True,
        )

        available = availability_for_hotel(
            self.hotel, self.check_in, self.check_out, adults=6, children=0,
        )

        self.assertEqual(len(available), 2)
        self.assertEqual(sum(
            item["available_rooms"] * item["max_occupancy"]
            for item in available
        ), 6)

    def test_estimate_warns_and_create_rejects_insufficient_guest_capacity(self):
        payload = self.payload()
        payload["adults"] = 6
        payload["children"] = 0
        payload["rooms"] = [{
            "core_room_type_id": self.room_type.core_room_type_id,
            "rate_plan_id": self.rate_plan.id,
            "quantity": 1,
            "extra_beds": 1,
        }]

        estimate = estimate_booking(payload)

        self.assertFalse(estimate["can_create_booking"])
        self.assertEqual(estimate["occupancy"], 6)
        self.assertEqual(estimate["guest_capacity"], 3)
        self.assertEqual(estimate["guest_capacity_shortfall"], 3)
        expected_warning = (
            "Your room selection cannot accommodate 6 guests. "
            "Please add more rooms or adjust your guest count to continue."
        )
        self.assertEqual(estimate["warning"], expected_warning)
        with self.assertRaisesMessage(ValidationError, expected_warning):
            create_booking(payload)

    def test_availability_returns_one_record_per_room_type(self):
        self.room_type.default_inventory = 6
        self.room_type.core_snapshot = {
            "extra_bed_available": True,
            "extra_bed_quantity": 3,
        }
        self.room_type.save(update_fields=["default_inventory", "core_snapshot"])
        for number in range(1, 5):
            PhysicalRoom.objects.create(
                hotel=self.hotel,
                room_type=self.room_type,
                room_number=f"EXTRA-3-{number}",
                ota_enabled=True,
                ota_sale_open=True,
                core_snapshot={"extra_bed_available": True, "extra_bed_quantity": 3},
            )
        for number in range(1, 3):
            PhysicalRoom.objects.create(
                hotel=self.hotel,
                room_type=self.room_type,
                room_number=f"EXTRA-0-{number}",
                ota_enabled=True,
                ota_sale_open=True,
                core_snapshot={"extra_bed_available": False, "extra_bed_quantity": 0},
            )

        available = availability_for_hotel(
            self.hotel, self.check_in, self.check_out, adults=1, children=0,
        )

        self.assertEqual(len(available), 1)
        self.assertEqual(available[0]["name"], self.room_type.name)
        self.assertEqual(available[0]["available_rooms"], 6)
        self.assertTrue(available[0]["extra_bed_available"])
        self.assertEqual(available[0]["extra_bed_quantity"], 3)
        self.assertNotIn("availability_variant_id", available[0])
        self.assertNotIn("extra_bed_count", available[0])

    def test_foreigner_uses_foreigner_period_and_daily_prices(self):
        foreign_rate_plan = RatePlan.objects.create(
            room_type=self.room_type,
            code="foreign-standard",
            name="Foreign Standard",
            guest_market=RatePlan.GuestMarket.FOREIGN,
            currency="USD",
            default_price=Decimal("40"),
        )
        RatePeriod.objects.create(
            rate_plan=foreign_rate_plan,
            name="High Season",
            start_date=self.check_in,
            end_date=self.check_out - timedelta(days=1),
            price=Decimal("55"),
        )
        DailyRate.objects.create(
            rate_plan=foreign_rate_plan,
            stay_date=self.check_in + timedelta(days=1),
            price=Decimal("65"),
        )
        available = availability_for_hotel(
            self.hotel,
            self.check_in,
            self.check_out,
            adults=2,
            guest_market="foreign",
        )
        prices = available[0]["rate_plans"][0]["nightly_prices"]
        self.assertEqual([item["price"] for item in prices], [Decimal("55"), Decimal("65")])

        payload = self.payload()
        payload["guest_market"] = "foreign"
        payload["rooms"][0]["rate_plan_id"] = foreign_rate_plan.id
        booking, _ = create_booking(payload)
        self.assertEqual(booking.grand_total, Decimal("240"))

    @override_settings(BOOKING_INVENTORY_WINDOW_DAYS=2)
    def test_core_sync_updates_default_plans_inventory_and_preserves_custom_plans(self):
        class StubCoreClient:
            local_price = 80000
            room_number = "801"

            def provisioning_bundle(self, core_business_id):
                return {
                    "access": {
                        "status": "active",
                        "package": "ota_pms",
                        "features": {
                            "online_booking": True,
                            "public_availability": True,
                            "room_assignment": True,
                            "walk_in_booking": True,
                        },
                    },
                    "business": {
                        "id": core_business_id,
                        "name": "Seed Hotel",
                        "status": True,
                        "address": "Merchant Address, Yangon",
                        "phone": "+959222222222",
                        "email": "merchant-contact@example.com",
                        "latitude": "16.866100",
                        "longitude": "96.195100",
                    },
                    "meal_plans": [
                        {
                            "id": 501,
                            "name": "Breakfast",
                            "description": "Breakfast buffet.",
                            "included_meals": ["breakfast"],
                            "meal_windows": {"breakfast": {"start": "06:30", "end": "10:00"}},
                            "availability": "guest_only",
                            "local_base_price": 20000,
                            "local_usd_display_price": 10,
                            "foreign_base_price": 30000,
                            "foreign_usd_display_price": 15,
                            "is_active": True,
                        },
                        {
                            "id": 502,
                            "name": "Half Board Package",
                            "description": "Breakfast and dinner.",
                            "plan_type": "package",
                            "package_pricing_mode": "sum_default_prices",
                            "components": [{"id": 501, "name": "Breakfast"}, {"id": 503, "name": "Dinner"}],
                            "effective_included_meals": ["breakfast", "dinner"],
                            "effective_meal_windows": {
                                "breakfast": {"start": "06:30", "end": "10:00"},
                                "dinner": {"start": "18:00", "end": "21:00"},
                            },
                            "effective_local_base_price": 100000,
                            "effective_local_usd_display_price": 25,
                            "effective_foreign_base_price": 130000,
                            "effective_foreign_usd_display_price": 33,
                            "is_active": True,
                        }
                    ],
                    "room_types": [{
                        "id": 901,
                        "name": "Seed Double",
                        "max_adults": 2,
                        "max_children": 1,
                        "max_occupancy": 3,
                        "is_active": True,
                        "rate_plans": [
                            {
                                "core_rate_plan_id": "room-901-local",
                                "code": "local-standard",
                                "name": "Local Standard Rate",
                                "guest_market": "local",
                                "currency": "MMK",
                                "base_price": self.local_price,
                                "usd_display_price": 40,
                                "refundable": None,
                            },
                            {
                                "core_rate_plan_id": "room-901-foreign",
                                "code": "foreign-standard",
                                "name": "Foreign Standard Rate",
                                "guest_market": "foreign",
                                "currency": "MMK",
                                "base_price": 100000,
                                "usd_display_price": 50,
                            },
                        ],
                        "meal_plans": [
                            {
                                "meal_plan": {
                                    "id": 501,
                                    "included_meals": ["breakfast"],
                                    "meal_windows": {"breakfast": {"start": "06:30", "end": "10:00"}},
                                },
                                "is_included": True,
                                "is_default": True,
                                "is_guest_selectable": True,
                                "use_hotel_default_price": True,
                            }
                        ],
                    }],
                    "physical_rooms": [
                        {
                            "id": 9901,
                            "room_type_id": 901,
                            "room_no": self.room_number,
                            "floor": "8",
                            "floor_data": {"id": 8008, "name": "8"},
                            "building": "Main Building",
                            "building_data": {"id": 7001, "name": "Main Building"},
                            "is_active": True,
                        },
                        {
                            "id": 9902,
                            "room_type_id": 901,
                            "room_no": "802",
                            "floor": "8",
                            "floor_data": {"id": 8008, "name": "8"},
                            "building": "Main Building",
                            "building_data": {"id": 7001, "name": "Main Building"},
                            "is_active": True,
                        },
                    ],
                }

        client = StubCoreClient()
        sync_business_from_core(99, client=client)
        hotel = Hotel.objects.get(core_business_id=99)
        self.assertEqual(hotel.package, Hotel.Package.OTA_PMS)
        self.assertEqual(hotel.address, "Merchant Address, Yangon")
        self.assertEqual(hotel.phone, "+959222222222")
        self.assertEqual(hotel.core_snapshot["email"], "merchant-contact@example.com")
        self.assertEqual(hotel.core_snapshot["latitude"], "16.866100")
        self.assertEqual(hotel.core_snapshot["longitude"], "96.195100")
        self.assertTrue(hotel.has_feature("online_booking"))
        self.assertTrue(hotel.has_feature("room_assignment"))
        package = hotel.meal_plans.get(core_meal_plan_id=502)
        self.assertEqual(package.plan_type, "package")
        self.assertEqual(package.local_base_price, Decimal("100000"))
        self.assertEqual(package.included_meals, ["breakfast", "dinner"])
        self.assertEqual(len(package.components), 2)
        room_type = RoomType.objects.get(hotel__core_business_id=99, core_room_type_id=901)
        # PMS inventory includes all active rooms; OTA availability applies the
        # separate ota_enabled selection when serving public inventory.
        self.assertEqual(room_type.default_inventory, 2)
        self.assertEqual(DailyInventory.objects.filter(room_type=room_type, total_rooms=2).count(), 3)
        room = PhysicalRoom.objects.get(core_physical_room_id=9901)
        self.assertFalse(room.ota_enabled)
        self.assertEqual(room.core_building_id, 7001)
        self.assertEqual(room.core_floor_id, 8008)
        custom = RatePlan.objects.create(
            room_type=room_type,
            code="local-saver",
            name="Local Saver",
            guest_market="local",
            currency="MMK",
            default_price=Decimal("70000"),
            refundable=False,
        )
        client.local_price = 90000
        client.room_number = "801-A"
        sync_business_from_core(99, client=client)

        renamed_room = PhysicalRoom.objects.get(
            hotel=hotel,
            core_physical_room_id=9901,
        )
        self.assertEqual(renamed_room.room_number, "801-A")
        self.assertEqual(
            PhysicalRoom.objects.filter(hotel=hotel, core_physical_room_id=9901).count(),
            1,
        )

        local_default = RatePlan.objects.get(core_rate_plan_id="room-901-local")
        custom.refresh_from_db()
        self.assertEqual(local_default.default_price, Decimal("90000"))
        self.assertEqual(local_default.base_price, Decimal("90000"))
        self.assertEqual(local_default.usd_display_price, Decimal("40"))
        self.assertTrue(local_default.refundable)
        foreign_default = RatePlan.objects.get(core_rate_plan_id="room-901-foreign")
        self.assertEqual(foreign_default.base_price, Decimal("100000"))
        self.assertEqual(foreign_default.usd_display_price, Decimal("50"))
        meal_plan = MealPlan.objects.get(hotel=hotel, core_meal_plan_id=501)
        self.assertEqual(meal_plan.name, "Breakfast")
        self.assertEqual(meal_plan.meal_windows["breakfast"]["start"], "06:30")
        self.assertTrue(meal_plan.includes_breakfast)
        room_type_meal_plan = RoomTypeMealPlan.objects.get(room_type=room_type, meal_plan=meal_plan)
        self.assertTrue(room_type_meal_plan.is_included)
        self.assertEqual(room_type_meal_plan.pricing_mode, RoomTypeMealPlan.PricingMode.INCLUDED_IN_ROOM_PRICE)
        self.assertEqual(room_type_meal_plan.effective_local_base_price, Decimal("0"))
        self.assertEqual(local_default.source, RatePlan.Source.CORE)
        self.assertTrue(local_default.is_default)
        self.assertEqual(custom.default_price, Decimal("70000"))
        self.assertEqual(custom.source, RatePlan.Source.BOOKING)
        self.assertEqual(room_type.rate_plans.count(), 3)

        hotel.package = Hotel.Package.PMS
        hotel.features = {"pms": True, "locally_preserved": True}
        hotel.access_snapshot = {"subscription_id": 123, "status": "active"}
        hotel.save(update_fields=["package", "features", "access_snapshot"])
        result = sync_business_from_core(99, client=client, preserve_access=True)
        hotel.refresh_from_db()
        self.assertTrue(result["access_preserved"])
        self.assertEqual(hotel.package, Hotel.Package.PMS)
        self.assertEqual(hotel.features, {"pms": True, "locally_preserved": True})
        self.assertEqual(hotel.access_snapshot, {"subscription_id": 123, "status": "active"})

    @override_settings(BOOKING_INVENTORY_WINDOW_DAYS=1)
    def test_core_sync_reconciles_recreated_room_by_hotel_and_room_number(self):
        hotel = Hotel.objects.create(core_business_id=99, name="Recreated Room Hotel")
        stale_room_type = RoomType.objects.create(
            hotel=hotel,
            core_room_type_id=700,
            name="Deleted Core Type",
        )
        stale_room = PhysicalRoom.objects.create(
            hotel=hotel,
            room_type=stale_room_type,
            core_physical_room_id=9001,
            room_number="101",
            status=PhysicalRoom.Status.VACANT,
            is_active=True,
        )

        class StubCoreClient:
            def provisioning_bundle(self, core_business_id):
                return {
                    "access": {"package": "ota_pms", "features": {}},
                    "business": {
                        "id": core_business_id,
                        "name": "Recreated Room Hotel",
                        "phone": [
                            "+95 9 123456789 extension 1001",
                            "+95 9 987654321 extension 2002",
                            "+95 1 234567 extension 3003",
                        ],
                        "status": True,
                    },
                    "meal_plans": [],
                    "room_types": [{
                        "id": 701,
                        "name": "Current Core Type",
                        "max_adults": 2,
                        "max_children": 0,
                        "max_occupancy": 2,
                        "is_active": True,
                        "rate_plans": [],
                        "meal_plans": [],
                    }],
                    "physical_rooms": [{
                        "id": 9002,
                        "room_type_id": 701,
                        "room_no": "101",
                        "floor": "1",
                        "building": "Main",
                        "is_active": True,
                    }],
                }

        result = sync_business_from_core(99, client=StubCoreClient())

        stale_room.refresh_from_db()
        stale_room_type.refresh_from_db()
        self.assertEqual(stale_room.core_physical_room_id, 9002)
        self.assertEqual(stale_room.room_type.core_room_type_id, 701)
        self.assertTrue(stale_room.is_active)
        self.assertFalse(stale_room_type.core_active)
        self.assertFalse(stale_room_type.booking_enabled)
        hotel.refresh_from_db()
        self.assertEqual(
            hotel.phone,
            "+95 9 123456789 extension 1001, +95 9 987654321 extension 2002, +95 1 234567 extension 3003",
        )
        self.assertEqual(PhysicalRoom.objects.filter(hotel=hotel, room_number="101").count(), 1)
        self.assertEqual(result["new_physical_rooms"], 0)

    @override_settings(BOOKING_INVENTORY_WINDOW_DAYS=2)
    def test_daily_inventory_auto_seed_adjusts_with_physical_room_count(self):
        self.hotel.package = Hotel.Package.OTA_PMS
        self.hotel.save(update_fields=["package"])
        PhysicalRoom.objects.create(hotel=self.hotel, room_type=self.room_type, room_number="801")
        room_802 = PhysicalRoom.objects.create(hotel=self.hotel, room_type=self.room_type, room_number="802")

        created = ensure_daily_inventory_for_room_type(self.room_type, start_date=self.check_in)
        self.assertEqual(created["created"], 3)
        self.assertEqual(self.room_type.daily_inventory.filter(total_rooms=2).count(), 3)
        self.room_type.refresh_from_db()
        self.assertEqual(self.room_type.default_inventory, 2)

        first = DailyInventory.objects.get(room_type=self.room_type, stay_date=self.check_in)
        first.reserved_rooms = 2
        first.save(update_fields=["reserved_rooms"])
        room_802.status = PhysicalRoom.Status.OUT_OF_SERVICE
        room_802.save(update_fields=["status"])

        adjusted = ensure_daily_inventory_for_room_type(self.room_type, start_date=self.check_in)
        self.assertEqual(adjusted["created"], 0)
        first.refresh_from_db()
        self.assertEqual(first.total_rooms, 2)
        self.assertEqual(
            list(self.room_type.daily_inventory.exclude(id=first.id).values_list("total_rooms", flat=True)),
            [1, 1],
        )


@override_settings(BOOKING_ADMIN_API_KEY="test-admin-key", CORE_JWT_SIGNING_KEY="test-core-jwt-key")
class BookingApiTests(BookingServiceTests):
    def test_hotel_document_code_setup_rejects_duplicate(self):
        headers = {
            "HTTP_X_BOOKING_ADMIN_KEY": "test-admin-key",
            "HTTP_X_BOOKING_BUSINESS_ID": str(self.hotel.core_business_id),
        }
        url = "/api/v1/admin/hotels/document-code/"
        self.assertEqual(self.client.put(url, {"code": "MAND"}, format="json", **headers).status_code, 200)
        self.assertEqual(self.client.get(url, **headers).data["data"]["code"], "MAND")
        second = Hotel.objects.create(core_business_id=999999, name="Second Hotel", document_code="GERD")
        second_headers = {**headers, "HTTP_X_BOOKING_BUSINESS_ID": str(second.core_business_id)}
        self.assertEqual(self.client.get(url, **second_headers).data["data"]["code"], "GERD")
        self.assertEqual(self.client.put(url, {"code": "GERD"}, format="json", **headers).status_code, 400)
        self.assertEqual(self.client.put(url, {"code": "ABC12"}, format="json", **headers).status_code, 400)
        self.assertEqual(self.client.get(url, HTTP_X_BOOKING_ADMIN_KEY="test-admin-key").status_code, 403)

        Booking.objects.create(
            reference="PMS-DOCUMENT-CODE-LOCK",
            hotel=second,
            source=Booking.Source.PMS,
            check_in=self.check_in,
            check_out=self.check_out,
            contact_name="PMS Guest",
            contact_phone="091111111",
        )
        changed = self.client.put(url, {"code": "NEWC"}, format="json", **second_headers)
        self.assertEqual(changed.status_code, 200, changed.data)
        self.assertEqual(changed.data["data"]["code"], "NEWC")
        self.assertTrue(
            Booking.objects.filter(
                hotel=second,
                reservation_code="GERD-RES-26-000001",
            ).exists()
        )
        next_reservation = Booking.objects.create(
            reference="PMS-DOCUMENT-CODE-AFTER-CHANGE",
            hotel=second,
            source=Booking.Source.PMS,
            check_in=self.check_in,
            check_out=self.check_out,
            contact_name="Next PMS Guest",
            contact_phone="092222222",
        )
        self.assertEqual(next_reservation.reservation_code, "NEWC-RES-26-000002")

    def test_invoice_charge_setup_prices_booking_and_hides_unconfigured_rows(self):
        headers = {
            "HTTP_X_BOOKING_ADMIN_KEY": "test-admin-key",
            "HTTP_X_BOOKING_BUSINESS_ID": str(self.hotel.core_business_id),
        }
        setup_url = "/api/v1/admin/hotels/ota-invoice-charges/"
        configured = self.client.put(setup_url, {
            "taxes": [
                {"title": "Hidden Tax", "mode": "do_not_show"},
                {"title": "Tax", "mode": "included"},
                {"title": "VAT", "mode": "percentage", "value": "5.00"},
                {"title": "Tourism Tax", "mode": "fixed", "value": "2000.00"},
            ],
            "service_charges": [
                {"title": "Service Charge", "mode": "percentage", "value": "10.00"},
                {
                    "title": "Resort Fee", "mode": "fixed", "value": "5000.00",
                    "calculation_basis": "per_booking_per_night",
                },
            ],
        }, format="json", **headers)
        self.assertEqual(configured.status_code, 200, configured.data)
        self.assertEqual(self.client.get(setup_url, **headers).data["data"], configured.data["data"])
        self.assertEqual(
            self.client.get("/api/v1/admin/hotels/pms-invoice-charges/", **headers).data["data"],
            {"taxes": [{
                "title": "Tax", "mode": "included", "value": "0.00",
                "calculation_basis": "per_booking_per_night",
                "charge_kind": "tax",
            }], "service_charges": [{
                "title": "Service Charge", "mode": "percentage", "value": "0.00",
                "calculation_basis": "per_booking_per_night",
                "charge_kind": "service_charge",
            }]},
        )

        ota_crud_url = "/api/v1/admin/ota-invoice-charges/"
        grouped = self.client.get(ota_crud_url, **headers)
        self.assertEqual(grouped.status_code, 200, grouped.data)
        self.assertEqual(
            [item["title"] for item in grouped.data["data"]["tax"]],
            ["Tax"],
        )
        self.assertEqual(
            [item["title"] for item in grouped.data["data"]["other_tax"]],
            ["Hidden Tax", "VAT", "Tourism Tax"],
        )
        self.assertEqual(
            [item["title"] for item in grouped.data["data"]["service_charge"]],
            ["Service Charge"],
        )
        self.assertEqual(
            [item["title"] for item in grouped.data["data"]["other_charge"]],
            ["Resort Fee"],
        )
        created_charge = self.client.post(ota_crud_url, {
            "charge_type": "service",
            "charge_kind": "other_charge",
            "title": "Cleaning Charge",
            "mode": "fixed",
            "value": "10000",
            "calculation_basis": "per_room_per_night",
        }, format="json", **headers)
        self.assertEqual(created_charge.status_code, 201, created_charge.data)
        self.assertEqual(
            created_charge.data["data"]["calculation_basis"],
            "per_room_per_night",
        )
        invalid_kind = self.client.post(ota_crud_url, {
            "charge_type": "tax",
            "charge_kind": "service_charge",
            "title": "Invalid Tax Kind",
            "mode": "fixed",
            "value": "500",
        }, format="json", **headers)
        self.assertEqual(invalid_kind.status_code, 400, invalid_kind.data)
        self.assertIn("invalid charge kind", str(invalid_kind.data).lower())
        charge_id = created_charge.data["data"]["id"]
        duplicate_name = self.client.post(ota_crud_url, {
            "charge_type": "tax",
            "charge_kind": "other_tax",
            "title": "  cleaning charge  ",
            "mode": "fixed",
            "value": "500",
        }, format="json", **headers)
        self.assertEqual(duplicate_name.status_code, 400, duplicate_name.data)
        self.assertIn("already exists", str(duplicate_name.data).lower())
        updated_charge = self.client.patch(f"{ota_crud_url}{charge_id}/", {
            "mode": "percentage",
            "value": "3",
        }, format="json", **headers)
        self.assertEqual(updated_charge.status_code, 200, updated_charge.data)
        self.hotel.refresh_from_db()
        cleaning = next(
            item for item in self.hotel.ota_invoice_charges["service_charges"]
            if item["title"] == "Cleaning Charge"
        )
        self.assertEqual(cleaning["mode"], "percentage")
        self.assertEqual(cleaning["value"], "3.00")
        self.assertEqual(cleaning["calculation_basis"], "per_room_per_night")
        deleted_charge = self.client.delete(f"{ota_crud_url}{charge_id}/", **headers)
        self.assertEqual(deleted_charge.status_code, 200, deleted_charge.data)
        self.assertEqual(deleted_charge.data["data"], {"id": charge_id})
        self.hotel.refresh_from_db()
        self.assertNotIn(
            "Cleaning Charge",
            [item["title"] for item in self.hotel.ota_invoice_charges["service_charges"]],
        )

        pms_grouped = self.client.get("/api/v1/admin/pms-invoice-charges/", **headers)
        self.assertEqual(pms_grouped.status_code, 200, pms_grouped.data)
        self.assertEqual(
            [item["title"] for item in pms_grouped.data["data"]["tax"]],
            ["Tax"],
        )
        self.assertEqual(
            [item["title"] for item in pms_grouped.data["data"]["service_charge"]],
            ["Service Charge"],
        )
        self.assertEqual(
            pms_grouped.data["data"]["service_charge"][0]["mode"],
            "percentage",
        )
        self.assertEqual(
            pms_grouped.data["data"]["service_charge"][0]["value"],
            "0.00",
        )
        self.assertEqual(pms_grouped.data["data"]["other_charge"], [])
        self.assertEqual(pms_grouped.data["data"]["other_tax"], [])

        pms_crud_url = "/api/v1/admin/pms-invoice-charges/"
        created_pms_charge = self.client.post(pms_crud_url, {
            "charge_type": "service",
            "charge_kind": "other_charge",
            "title": "PMS Cleaning Charge",
            "mode": "fixed",
            "value": "5000",
        }, format="json", **headers)
        self.assertEqual(created_pms_charge.status_code, 201, created_pms_charge.data)
        pms_charge_id = created_pms_charge.data["data"]["id"]
        deleted_pms_charge = self.client.delete(
            f"{pms_crud_url}{pms_charge_id}/", **headers
        )
        self.assertEqual(deleted_pms_charge.status_code, 200, deleted_pms_charge.data)
        self.assertEqual(deleted_pms_charge.data["data"], {"id": pms_charge_id})
        self.assertEqual(self.client.get(setup_url, HTTP_X_BOOKING_ADMIN_KEY="test-admin-key").status_code, 403)
        other_hotel = Hotel.objects.create(core_business_id=999998, name="Other Charge Hotel")
        other_headers = {**headers, "HTTP_X_BOOKING_BUSINESS_ID": str(other_hotel.core_business_id)}
        self.assertEqual(
            self.client.get(setup_url, **other_headers).data["data"],
            {"taxes": [], "service_charges": []},
        )

        payload = self.payload()
        estimate = estimate_booking(payload)
        self.assertEqual(estimate["service_charge_total"], Decimal("42000"))
        self.assertEqual(estimate["tax_total"], Decimal("20000"))
        self.assertEqual(estimate["grand_total"], Decimal("382000"))

        booking, _ = create_booking(payload)
        invoice = booking.invoices.get(invoice_type=Invoice.Type.ROOM_BOOKING)
        self.assertEqual(booking.service_charge_total, Decimal("42000"))
        self.assertEqual(booking.tax_total, Decimal("20000"))
        self.assertEqual(booking.invoice_charge_snapshot["taxes"][0]["amount"], "0")
        self.assertEqual(booking.grand_total, Decimal("382000"))
        self.assertEqual(invoice.subtotal, Decimal("362000"))
        self.assertEqual(invoice.total, Decimal("382000"))
        self.assertEqual(
            list(invoice.lines.filter(metadata__line_type="invoice_service_charge").values_list("description", "total")),
            [("Service Charge", Decimal("32000")), ("Resort Fee", Decimal("10000"))],
        )

        self.hotel.refresh_from_db()
        self.hotel.ota_invoice_charges = {"taxes": [], "service_charges": []}
        self.hotel.save(update_fields=["ota_invoice_charges"])
        self.assertEqual(booking.invoice_charge_snapshot["taxes"][1]["mode"], "included")
        unconfigured_estimate = estimate_booking(payload)
        self.assertEqual(unconfigured_estimate["tax_total"], Decimal("0"))
        self.assertEqual(unconfigured_estimate["service_charge_total"], Decimal("0"))
        self.assertEqual(unconfigured_estimate["invoice_charges"], {"taxes": [], "service_charges": []})

    def test_admin_booking_detail_includes_hotel_check_times(self):
        self.hotel.check_in_time = datetime.strptime("14:30", "%H:%M").time()
        self.hotel.check_out_time = datetime.strptime("11:00", "%H:%M").time()
        self.hotel.save(update_fields=["check_in_time", "check_out_time"])
        booking, _ = create_booking(self.payload())
        booking_room = booking.rooms.get()
        booking_room.preference_snapshot = {
            "requested": {
                "preference_standard": "large_bed",
                "core_bed_type_id": 12,
                "smoking_type": "non_smoking",
                "core_custom_option_value_ids": [31, 32],
            },
            "selected": {
                "bed": {"core_value_id": 12, "name": "King Bed"},
                "smoking": {"value": "non_smoking"},
                "custom_options": [
                    {"core_value_id": 31, "name": "High Floor"},
                    {"core_value_id": 32, "name": "Quiet Room"},
                ],
            },
        }
        booking_room.save(update_fields=["preference_snapshot"])

        response = self.client.get(
            f"/api/v1/admin/bookings/{booking.id}/",
            HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
            HTTP_X_BOOKING_BUSINESS_ID=str(self.hotel.core_business_id),
        )

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["data"]["hotel"]["check_in_time"], "14:30:00")
        self.assertEqual(response.data["data"]["hotel"]["check_out_time"], "11:00:00")
        room_data = response.data["data"]["rooms"][0]
        self.assertEqual(
            room_data["preferences"],
            {
                "preference_standard": "large_bed",
                "core_bed_type_id": 12,
                "smoking_type": "non_smoking",
                "core_custom_option_value_ids": [31, 32],
            },
        )
        self.assertEqual(
            room_data["preference_details"]["preference_standard"],
            {"value": "large_bed", "label": "Large Bed"},
        )
        self.assertEqual(room_data["preference_details"]["bed"]["name"], "King Bed")
        self.assertEqual(
            [option["name"] for option in room_data["preference_details"]["custom_options"]],
            ["High Floor", "Quiet Room"],
        )

    def test_admin_booking_detail_splits_room_and_breakfast_totals(self):
        self.rate_plan.base_price = Decimal("1000")
        self.rate_plan.default_price = Decimal("1000")
        self.rate_plan.save(update_fields=["base_price", "default_price"])
        self.room_type.breakfast_plan_type = RoomType.BreakfastPlanType.CUSTOM_PRICE
        self.room_type.breakfast_custom_local_base_price = Decimal("10000")
        self.room_type.save(update_fields=[
            "breakfast_plan_type", "breakfast_custom_local_base_price",
        ])
        payload = self.payload()
        payload["rooms"][0]["breakfast_selected"] = True
        booking, _ = create_booking(payload)

        response = self.client.get(
            f"/api/v1/admin/bookings/{booking.id}/",
            HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
            HTTP_X_BOOKING_BUSINESS_ID=str(self.hotel.core_business_id),
        )

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["data"]["room_total"], Decimal("84000"))
        self.assertEqual(response.data["data"]["room_charge_total"], Decimal("4000"))
        self.assertEqual(response.data["data"]["breakfast_total"], Decimal("80000"))
        self.assertEqual(response.data["data"]["total_adults"], 4)
        self.assertEqual(response.data["data"]["total_children"], 0)

        booking_room = booking.rooms.get()
        booking_room.breakfast_snapshot = {
            **booking_room.breakfast_snapshot,
            "selected": False,
        }
        booking_room.save(update_fields=["breakfast_snapshot"])
        unselected_response = self.client.get(
            f"/api/v1/admin/bookings/{booking.id}/",
            HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
            HTTP_X_BOOKING_BUSINESS_ID=str(self.hotel.core_business_id),
        )
        self.assertEqual(unselected_response.status_code, 200, unselected_response.data)
        self.assertEqual(unselected_response.data["data"]["breakfast_total"], Decimal("0"))

    def test_admin_booking_detail_includes_rate_plan_object(self):
        booking, _ = create_booking(self.payload())

        response = self.client.get(
            f"/api/v1/admin/bookings/{booking.id}/",
            HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
            HTTP_X_BOOKING_BUSINESS_ID=str(self.hotel.core_business_id),
        )

        self.assertEqual(response.status_code, 200, response.data)
        room = response.data["data"]["rooms"][0]
        self.assertEqual(room["rate_plan_id"], self.rate_plan.id)
        self.assertEqual(room["rate_plan"]["id"], self.rate_plan.id)
        self.assertEqual(room["rate_plan"]["name"], self.rate_plan.name)
        self.assertEqual(room["rate_plan"]["base_price"], 80000.0)

    def test_admin_booking_detail_includes_physical_room_data(self):
        booking, _ = create_booking(self.payload())
        booking_room = booking.rooms.get()
        physical_room = PhysicalRoom.objects.create(
            hotel=self.hotel,
            room_type=self.room_type,
            core_physical_room_id=9301,
            core_building_id=81,
            core_floor_id=82,
            room_number="M 303",
            building="Main",
            floor="3",
            core_snapshot={
                "room_standard": {"id": 1, "name": "Double Room"},
                "beds": [{"quantity": 1, "bed_type": {"id": 2, "name": "King Bed"}}],
                "room_views": [{"id": 3, "name": "City View"}],
                "room_area": 301,
                "area_unit": "sqft",
            },
        )
        assignment = RoomAssignment.objects.create(
            booking_room=booking_room,
            physical_room=physical_room,
        )

        response = self.client.get(
            f"/api/v1/admin/bookings/{booking.id}/",
            HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
            HTTP_X_BOOKING_BUSINESS_ID=str(self.hotel.core_business_id),
        )

        self.assertEqual(response.status_code, 200, response.data)
        room = response.data["data"]["rooms"][0]
        self.assertEqual(room["room_type"]["room_type_id"], self.room_type.id)
        self.assertEqual(
            room["room_type"]["core_room_type_id"],
            self.room_type.core_room_type_id,
        )
        self.assertEqual(room["room_type"]["name"], self.room_type.name)
        physical = room["assigned_physical_rooms"][0]
        self.assertEqual(physical["assignment_id"], assignment.id)
        self.assertEqual(physical["id"], physical_room.id)
        self.assertEqual(physical["room_number"], "M 303")
        self.assertEqual(physical["room_standard"]["name"], "Double Room")
        self.assertEqual(physical["bed_type"]["name"], "King Bed")
        self.assertEqual(physical["room_view"]["name"], "City View")
        self.assertEqual(physical["room_area"], 301)
        self.assertEqual(physical["area_unit"], "sqft")
        self.assertEqual(physical["room_area_text"], "301 sqft")

    def test_public_availability_can_ignore_occupancy_filter(self):
        PhysicalRoom.objects.create(
            hotel=self.hotel,
            room_type=self.room_type,
            room_number="OTA-IGNORE-OCCUPANCY-1",
            ota_enabled=True,
            ota_sale_open=True,
        )
        url = f"/api/v1/public/hotels/{self.hotel.core_business_id}/availability/"
        params = {
            "check_in": self.check_in,
            "check_out": self.check_out,
            "adults": 7,
            "children": 0,
            "guest_market": "local",
        }

        normal = self.client.get(url, params)
        self.assertEqual(normal.status_code, 200, normal.data)
        self.assertEqual(normal.data["data"]["room_types"], [])

        ignored = self.client.get(url, {**params, "ignore_occupancy": "true"})
        self.assertEqual(ignored.status_code, 200, ignored.data)
        self.assertEqual(len(ignored.data["data"]["room_types"]), 1)

    def test_public_hotel_serializer_includes_coordinates_from_core_snapshot(self):
        self.hotel.core_snapshot = {"latitude": 16.8409, "longitude": 96.1735}
        self.hotel.save(update_fields=["core_snapshot"])

        data = PublicHotelSerializer(self.hotel).data

        self.assertEqual(data["latitude"], 16.8409)
        self.assertEqual(data["longitude"], 96.1735)

    def test_bulk_ota_hotel_ids_returns_only_ota_sellable_candidates(self):
        PhysicalRoom.objects.create(
            hotel=self.hotel,
            room_type=self.room_type,
            core_physical_room_id=70000,
            room_number="OTA-ENABLED-1",
            ota_enabled=True,
            ota_sale_open=True,
        )
        for snapshot, expected in (
            ({}, [self.hotel.core_business_id]),
            ({"public_booking_enabled": True}, [self.hotel.core_business_id]),
            ({"public_booking_enabled": False}, []),
        ):
            with self.subTest(snapshot=snapshot):
                self.hotel.access_snapshot = snapshot
                self.hotel.save(update_fields=["access_snapshot"])
                response = self.client.post(
                    "/api/v1/admin/ota/hotel-ids/",
                    {"business_ids": [self.hotel.core_business_id, 999999]},
                    format="json",
                    HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
                )
                self.assertEqual(response.status_code, 200, response.data)
                self.assertEqual(response.data["data"]["ota_business_ids"], expected)

    def test_bulk_hotel_availability_returns_only_available_candidate_ids(self):
        PhysicalRoom.objects.create(
            hotel=self.hotel,
            room_type=self.room_type,
            core_physical_room_id=70001,
            room_number="OTA-AVAILABLE-1",
            ota_enabled=True,
            ota_sale_open=True,
        )
        response = self.client.post(
            "/api/v1/admin/availability/hotel-ids/",
            {
                "business_ids": [self.hotel.core_business_id, 999999],
                "check_in": self.check_in,
                "check_out": self.check_out,
            },
            format="json",
            HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
        )

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(
            response.data["data"]["available_business_ids"],
            [self.hotel.core_business_id],
        )

    def test_bulk_hotel_availability_excludes_non_ota_package(self):
        self.hotel.package = Hotel.Package.PMS
        self.hotel.save(update_fields=["package"])
        PhysicalRoom.objects.create(
            hotel=self.hotel,
            room_type=self.room_type,
            core_physical_room_id=70002,
            room_number="PMS-ONLY-1",
            ota_enabled=True,
            ota_sale_open=True,
        )

        response = self.client.post(
            "/api/v1/admin/availability/hotel-ids/",
            {
                "business_ids": [self.hotel.core_business_id],
                "check_in": self.check_in,
                "check_out": self.check_out,
            },
            format="json",
            HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
        )

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["data"]["available_business_ids"], [])

    def test_ota_revenue_includes_normalized_hotel_cancellation_policy(self):
        self.hotel.core_snapshot = {
            "hotel_cancellation_policy": {
                "type": "free_full_refund",
                "description": "Free cancellation before check-in.",
            },
        }
        self.hotel.save(update_fields=["core_snapshot"])
        payload = self.payload()
        payload["source"] = Booking.Source.OTA
        booking, _ = create_booking(payload)
        record_payment(booking, {
            "provider": "cash",
            "amount": booking.grand_total,
            "status": Payment.Status.PAID,
        })

        response = self.client.get(
            "/api/v1/admin/ota-revenue/",
            HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
            HTTP_X_BOOKING_BUSINESS_ID=str(self.hotel.core_business_id),
        )

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(
            response.data["data"]["hotel_cancellation_policy"],
            {
                "type": "full_refund",
                "name": "Fully Refund",
                "description": "Free cancellation before check-in.",
            },
        )
        self.assertNotIn("hotel_cancellation_policy", response.data["data"]["records"][0])

        booking.refresh_from_db()
        searched = self.client.get(
            "/api/v1/admin/ota-revenue/",
            {"search": booking.booking_code[-6:]},
            HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
            HTTP_X_BOOKING_BUSINESS_ID=str(self.hotel.core_business_id),
        )
        self.assertEqual(searched.status_code, 200, searched.data)
        self.assertEqual(searched.data["data"]["count"], 1)
        self.assertEqual(
            searched.data["data"]["records"][0]["booking_code"],
            booking.booking_code,
        )

        searched_by_uuid = self.client.get(
            "/api/v1/admin/ota-revenue/",
            {"booking_id": str(booking.id)},
            HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
            HTTP_X_BOOKING_BUSINESS_ID=str(self.hotel.core_business_id),
        )
        self.assertEqual(searched_by_uuid.status_code, 200, searched_by_uuid.data)
        self.assertEqual(searched_by_uuid.data["data"]["count"], 1)

        check_in_filtered = self.client.get(
            "/api/v1/admin/ota-revenue/",
            {"date_from": self.check_in, "date_to": self.check_in},
            HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
            HTTP_X_BOOKING_BUSINESS_ID=str(self.hotel.core_business_id),
        )
        self.assertEqual(check_in_filtered.status_code, 200, check_in_filtered.data)
        self.assertEqual(check_in_filtered.data["data"]["count"], 1)

        excluded = self.client.get(
            "/api/v1/admin/ota-revenue/",
            {
                "date_from": self.check_in + timedelta(days=1),
                "date_to": self.check_in + timedelta(days=1),
            },
            HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
            HTTP_X_BOOKING_BUSINESS_ID=str(self.hotel.core_business_id),
        )
        self.assertEqual(excluded.status_code, 200, excluded.data)
        self.assertEqual(excluded.data["data"]["count"], 0)

        self.hotel.core_snapshot = {}
        self.hotel.save(update_fields=["core_snapshot"])
        default_policy = self.client.get(
            "/api/v1/admin/ota-revenue/",
            HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
            HTTP_X_BOOKING_BUSINESS_ID=str(self.hotel.core_business_id),
        )
        self.assertEqual(default_policy.status_code, 200, default_policy.data)
        self.assertEqual(default_policy.data["data"]["hotel_cancellation_policy"], {
            "type": "non_refundable",
            "name": "Non-Refundable",
        })

    @override_settings(BOOKING_ADMIN_API_KEY="test-admin-key")
    def test_ota_revenue_excludes_later_pms_invoice_payments(self):
        payload = self.payload()
        payload["source"] = Booking.Source.OTA
        booking, _ = create_booking(payload)
        ota_amount = booking.grand_total
        ota_payment = record_payment(booking, {
            "provider": Payment.Provider.CASH,
            "amount": ota_amount,
            "status": Payment.Status.PAID,
        })
        pms_invoice = create_invoice(
            booking,
            Invoice.Type.EXTRA_SERVICE,
            [{
                "description": "Hotel-side meal plan",
                "quantity": 1,
                "unit_price": Decimal("39900"),
            }],
            charge_scope=Invoice.ChargeScope.PMS,
        )
        pms_payment = record_payment(booking, {
            "invoice_id": pms_invoice.id,
            "provider": Payment.Provider.CASH,
            "amount": Decimal("39900"),
            "status": Payment.Status.PAID,
        })

        sync_payment_ledger(ota_payment)
        self.assertEqual(sync_payment_ledger(pms_payment), [])
        self.assertEqual(
            set(OTARevenueLedger.objects.values_list("payment_id", flat=True)),
            {ota_payment.id},
        )

        response = self.client.get(
            "/api/v1/admin/ota-revenue/",
            HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
            HTTP_X_BOOKING_BUSINESS_ID=str(self.hotel.core_business_id),
        )

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["data"]["count"], 1)
        self.assertEqual(
            Decimal(str(response.data["data"]["records"][0]["gross_amount"])),
            ota_amount,
        )

    def test_admin_meal_plan_list_supports_business_default_and_package_type_filters(self):
        matching = MealPlan.objects.create(
            hotel=self.hotel,
            core_meal_plan_id=91001,
            name="Default Single Breakfast",
            plan_type=MealPlan.PlanType.SINGLE,
            included_meals=["breakfast"],
            is_default_for_room_type_breakfast=True,
            local_base_price=Decimal("20000"),
            local_usd_display_price=Decimal("8"),
            foreign_base_price=Decimal("25000"),
            foreign_usd_display_price=Decimal("10"),
        )
        MealPlan.objects.create(
            hotel=self.hotel,
            core_meal_plan_id=91002,
            name="Breakfast Package",
            plan_type=MealPlan.PlanType.PACKAGE,
        )
        other_hotel = Hotel.objects.create(core_business_id=78, name="Other Hotel")
        MealPlan.objects.create(
            hotel=other_hotel,
            core_meal_plan_id=91003,
            name="Other Default Single Breakfast",
            plan_type=MealPlan.PlanType.SINGLE,
            included_meals=["breakfast"],
            is_default_for_room_type_breakfast=True,
        )

        response = self.client.get(
            "/api/v1/admin/meal-plans/",
            {
                "business_id": self.hotel.core_business_id,
                "is_default_for_room_type_breakfast": "true",
                "package_type": "single",
                "guest_market": "foreign",
            },
            HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
        )

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual([item["id"] for item in response.data["data"]], [matching.id])
        item = response.data["data"][0]
        self.assertEqual(item["effective_price"], 25000.0)
        self.assertEqual(item["currency"], "MMK")
        self.assertEqual(item["usd_display"], 10.0)
        self.assertNotIn("local_base_price", item)
        self.assertNotIn("foreign_base_price", item)

    def test_admin_meal_plan_list_rejects_invalid_business_and_package_type_filters(self):
        invalid_business = self.client.get(
            "/api/v1/admin/meal-plans/",
            {"business_id": "invalid"},
            HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
        )
        invalid_package_type = self.client.get(
            "/api/v1/admin/meal-plans/",
            {"package_type": "invalid"},
            HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
        )
        invalid_default = self.client.get(
            "/api/v1/admin/meal-plans/",
            {"is_default_for_room_type_breakfast": "invalid"},
            HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
        )
        invalid_guest_market = self.client.get(
            "/api/v1/admin/meal-plans/",
            {"guest_market": "invalid"},
            HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
        )

        self.assertEqual(invalid_business.status_code, 400, invalid_business.data)
        self.assertEqual(invalid_package_type.status_code, 400, invalid_package_type.data)
        self.assertEqual(invalid_default.status_code, 400, invalid_default.data)
        self.assertEqual(invalid_guest_market.status_code, 400, invalid_guest_market.data)

    def test_physical_room_history_records_status_block_and_checkout_actions(self):
        room = PhysicalRoom.objects.create(
            hotel=self.hotel,
            room_type=self.room_type,
            room_number="HIST-01",
            core_physical_room_id=9129,
        )
        headers = {
            "HTTP_X_BOOKING_ADMIN_KEY": "test-admin-key",
            "HTTP_X_BOOKING_BUSINESS_ID": str(self.hotel.core_business_id),
            "HTTP_X_CORE_USER_ID": "501",
            "HTTP_X_CORE_USER_NAME": "Staff One",
        }

        oos = self.client.patch(
            f"/api/v1/admin/physical-rooms/{room.id}/",
            {"status": "out_of_service", "note": "Air conditioner repair"},
            format="json",
            **headers,
        )
        self.assertEqual(oos.status_code, 200, oos.data)
        room.refresh_from_db()
        oos_event = room.action_history.get(action="out_of_service_started")
        self.assertEqual(oos_event.actor_type, "hotel_admin")
        self.assertEqual(oos_event.actor_core_user_id, 501)
        self.assertEqual(oos_event.note, "Air conditioner repair")

        restored = self.client.patch(
            f"/api/v1/admin/physical-rooms/{room.id}/",
            {"status": "vacant", "note": "Repair completed"},
            format="json",
            **headers,
        )
        self.assertEqual(restored.status_code, 200, restored.data)
        block_response = self.client.post(
            "/api/v1/admin/room-blocks/",
            {
                "physical_room": room.id,
                "start_date": str(self.check_out + timedelta(days=1)),
                "end_date": str(self.check_out + timedelta(days=2)),
                "note": "Held for VIP",
            },
            format="json",
            **headers,
        )
        self.assertEqual(block_response.status_code, 201, block_response.data)
        unblock_response = self.client.post(
            f"/api/v1/admin/room-blocks/{block_response.data['data']['id']}/unblock/",
            {}, format="json", **headers,
        )
        self.assertEqual(unblock_response.status_code, 200, unblock_response.data)

        booking = create_walk_in_booking(
            {
                "physical_room_id": room.id,
                "rate_plan_id": self.rate_plan.id,
                "check_in": self.check_in,
                "check_out": self.check_out,
                "contact_name": "History Guest",
                "contact_phone": "091111111",
                "guest_market": "local",
                "adults": 1,
                "children": 0,
            },
            core_business_id=self.hotel.core_business_id,
            check_in_immediately=True,
        )
        checkout = self.client.post(
            f"/api/v1/admin/bookings/{booking.id}/check-out/", {}, format="json", **headers,
        )
        self.assertEqual(checkout.status_code, 200, checkout.data)

        history = self.client.get(
            f"/api/v1/admin/physical-rooms/{room.core_physical_room_id}/history/", **headers,
        )
        self.assertEqual(history.status_code, 200, history.data)
        actions = [item["action"] for item in history.data["data"]]
        self.assertIn("out_of_service", actions)
        self.assertIn("oos_repaired", actions)
        self.assertIn("block_created", actions)
        self.assertIn("unblocked", actions)
        self.assertIn("checked_out", actions)
        self.assertNotIn("cleaning_started", actions)
        checked_out = next(item for item in history.data["data"] if item["action"] == "checked_out")
        self.assertEqual(checked_out["booking_reference"], booking.reference)
        self.assertEqual(checked_out["guest_name"], "History Guest")
        self.assertEqual(checked_out["actor"]["core_user_id"], 501)
        self.assertEqual(checked_out["actor"]["name"], "Staff One")
        self.assertEqual(checked_out["guest"]["name"], "History Guest")
        self.assertTrue(checked_out["created_at"].endswith("Z"), checked_out["created_at"])

        board = self.client.get(
            "/api/v1/admin/room-board/", {"date": str(self.check_out)}, **headers,
        )
        board_room = next(item for item in board.data["data"]["rooms"] if item["id"] == room.id)
        self.assertEqual(board_room["display_status"], "cleaning")
        self.assertIn("Cleaning | Checked out:", board_room["timeline_text"])

        vacant = self.client.patch(
            f"/api/v1/admin/physical-rooms/{room.id}/",
            {"status": "vacant", "note": "Available"},
            format="json",
            **headers,
        )
        self.assertEqual(vacant.status_code, 200, vacant.data)
        latest_event = room.action_history.order_by("-created_at", "-id").first()
        self.assertEqual(latest_event.action, PhysicalRoomActionHistory.Action.CLEANING_COMPLETED)
        self.assertEqual(latest_event.old_status, PhysicalRoom.Status.CLEANING)
        self.assertEqual(latest_event.new_status, PhysicalRoom.Status.VACANT)

        history = self.client.get(
            f"/api/v1/admin/physical-rooms/{room.core_physical_room_id}/history/", **headers,
        )
        cleaned = next(item for item in history.data["data"] if item["action"] == "cleaned")
        self.assertEqual(cleaned["raw_action"], "cleaning_completed")
        self.assertEqual(cleaned["action_label"], "Cleaned")

        raw_history = self.client.get(
            f"/api/v1/admin/physical-rooms/{room.core_physical_room_id}/history/",
            {"include_system_events": "true"},
            **headers,
        )
        self.assertIn("cleaning_started", [
            item["raw_action"] for item in raw_history.data["data"]
        ])

    def test_room_block_date_range_updates_board_inventory_and_prevents_walk_in(self):
        room = PhysicalRoom.objects.create(hotel=self.hotel, room_type=self.room_type, room_number="VIP-01")
        headers = {
            "HTTP_X_BOOKING_ADMIN_KEY": "test-admin-key",
            "HTTP_X_BOOKING_BUSINESS_ID": str(self.hotel.core_business_id),
        }
        created = self.client.post(
            "/api/v1/admin/room-blocks/",
            {
                "physical_room": room.id,
                "start_date": str(self.check_in),
                "end_date": str(self.check_out),
                "note": "Held for VIP guest",
            },
            format="json",
            **headers,
        )
        self.assertEqual(created.status_code, 201, created.data)
        board = self.client.get("/api/v1/admin/room-board/", {"date": str(self.check_in)}, **headers)
        board_room = next(item for item in board.data["data"]["rooms"] if item["id"] == room.id)
        self.assertEqual(board_room["display_status"], "blocked")
        self.assertEqual(board_room["block"]["note"], "Held for VIP guest")
        self.assertEqual(
            board_room["timeline_text"],
            f"Blocked: {self.check_in.isoformat()} to {self.check_out.isoformat()}",
        )
        self.assertEqual(board_room["timeline"]["block"]["start_date"], str(self.check_in))
        self.assertEqual(board_room["timeline"]["block"]["end_date"], str(self.check_out))
        self.assertEqual(board.data["data"]["summary"]["blocked"], 1)
        inventory = DailyInventory.objects.get(room_type=self.room_type, stay_date=self.check_in)
        self.assertEqual(inventory.total_rooms, 0)

        unavailable = self.client.post(
            "/api/v1/admin/walk-in-bookings/",
            {
                "physical_room_id": room.id,
                "rate_plan_id": self.rate_plan.id,
                "check_in": str(self.check_in),
                "check_out": str(self.check_out),
                "contact_name": "Blocked Guest",
                "contact_phone": "091111111",
                "guest_market": "local",
                "adults": 1,
                "children": 0,
                "guests": [{"name": "Blocked Guest", "is_primary": True}],
            },
            format="json",
            **headers,
        )
        self.assertEqual(unavailable.status_code, 400, unavailable.data)

        unblocked = self.client.post(
            f"/api/v1/admin/room-blocks/{created.data['data']['id']}/unblock/",
            {},
            format="json",
            **headers,
        )
        self.assertEqual(unblocked.status_code, 200, unblocked.data)
        self.assertFalse(unblocked.data["data"]["is_active"])

        board = self.client.get("/api/v1/admin/room-board/", {"date": str(self.check_in)}, **headers)
        board_room = next(item for item in board.data["data"]["rooms"] if item["id"] == room.id)
        self.assertEqual(board_room["display_status"], "available")
        self.assertEqual(board.data["data"]["summary"]["blocked"], 0)
        inventory.refresh_from_db()
        self.assertEqual(inventory.total_rooms, 1)

    def test_checkout_day_shows_occupied_until_checkout_then_blocked(self):
        room = PhysicalRoom.objects.create(
            hotel=self.hotel,
            room_type=self.room_type,
            room_number="BLOCK-AFTER-STAY",
        )
        booking = create_walk_in_booking(
            {
                "physical_room_id": room.id,
                "rate_plan_id": self.rate_plan.id,
                "check_in": self.check_in,
                "check_out": self.check_out,
                "contact_name": "Checkout Guest",
                "contact_phone": "091111111",
                "guest_market": "local",
                "adults": 1,
                "children": 0,
                "guests": [{"name": "Checkout Guest", "is_primary": True}],
                "payment": {"provider": "cash", "status": "paid", "payment_type": "full_payment"},
            },
            core_business_id=self.hotel.core_business_id,
            check_in_immediately=True,
        )
        headers = {
            "HTTP_X_BOOKING_ADMIN_KEY": "test-admin-key",
            "HTTP_X_BOOKING_BUSINESS_ID": str(self.hotel.core_business_id),
        }
        block = self.client.post(
            "/api/v1/admin/room-blocks/",
            {
                "physical_room": room.id,
                "start_date": str(self.check_out),
                "end_date": str(self.check_out + timedelta(days=2)),
                "note": "VIP hold after checkout",
            },
            format="json",
            **headers,
        )
        self.assertEqual(block.status_code, 201, block.data)

        before_checkout = self.client.get(
            "/api/v1/admin/room-board/", {"date": str(self.check_out)}, **headers,
        )
        before_room = next(item for item in before_checkout.data["data"]["rooms"] if item["id"] == room.id)
        self.assertEqual(before_room["display_status"], "occupied")
        self.assertEqual(str(before_room["current_booking"]["id"]), str(booking.id))
        self.assertEqual(before_room["block_status"], "currently_blocked")

        checkout = self.client.post(
            f"/api/v1/admin/bookings/{booking.id}/check-out/", {}, format="json", **headers,
        )
        self.assertEqual(checkout.status_code, 200, checkout.data)

        after_checkout = self.client.get(
            "/api/v1/admin/room-board/", {"date": str(self.check_out)}, **headers,
        )
        after_room = next(item for item in after_checkout.data["data"]["rooms"] if item["id"] == room.id)
        self.assertEqual(after_room["operational_status"], PhysicalRoom.Status.CLEANING)
        self.assertEqual(after_room["display_status"], "blocked")
        self.assertIsNone(after_room["current_booking"])
        self.assertEqual(after_room["timeline"]["type"], "blocked")

    def test_room_block_rejects_reserved_or_occupied_date_range(self):
        room = PhysicalRoom.objects.create(hotel=self.hotel, room_type=self.room_type, room_number="O01")
        booking = create_walk_in_booking(
            {
                "physical_room_id": room.id,
                "rate_plan_id": self.rate_plan.id,
                "check_in": self.check_in,
                "check_out": self.check_out,
                "contact_name": "Current Guest",
                "contact_phone": "091111111",
                "guest_market": "local",
                "adults": 1,
                "children": 0,
                "guests": [{"name": "Current Guest", "is_primary": True}],
            },
            core_business_id=self.hotel.core_business_id,
        )
        self.assertEqual(booking.status, Booking.Status.CHECKED_IN)
        response = self.client.post(
            "/api/v1/admin/room-blocks/",
            {
                "physical_room": room.id,
                "start_date": str(self.check_in),
                "end_date": str(self.check_out),
                "note": "Conflicting VIP block",
            },
            format="json",
            HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
            HTTP_X_BOOKING_BUSINESS_ID=str(self.hotel.core_business_id),
        )
        self.assertEqual(response.status_code, 400, response.data)
        error_message = " ".join(response.data["error"])
        self.assertIn(booking.reference, error_message)
        self.assertIn("occupied", error_message)
        self.assertIn(str(booking.check_in), error_message)
        self.assertIn(str(booking.check_out), error_message)
        conflicts = response.data["data"]["conflict_bookings"]
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(conflicts[0]["booking_id"], str(booking.id))
        self.assertEqual(conflicts[0]["reference"], booking.reference)
        self.assertEqual(conflicts[0]["status"], "occupied")
        self.assertEqual(conflicts[0]["check_in"], str(booking.check_in))
        self.assertEqual(conflicts[0]["check_out"], str(booking.check_out))
        self.assertFalse(PhysicalRoomBlock.objects.exists())

    def test_room_block_conflict_message_identifies_reserved_booking(self):
        room = PhysicalRoom.objects.create(hotel=self.hotel, room_type=self.room_type, room_number="R01")
        booking = create_walk_in_booking(
            {
                "physical_room_id": room.id,
                "rate_plan_id": self.rate_plan.id,
                "check_in": self.check_in,
                "check_out": self.check_out,
                "contact_name": "Reserved Guest",
                "contact_phone": "091111111",
                "guest_market": "local",
                "adults": 1,
                "children": 0,
                "guests": [{"name": "Reserved Guest", "is_primary": True}],
            },
            core_business_id=self.hotel.core_business_id,
            check_in_immediately=False,
        )
        response = self.client.post(
            "/api/v1/admin/room-blocks/",
            {
                "physical_room": room.id,
                "start_date": str(self.check_in),
                "end_date": str(self.check_out),
            },
            format="json",
            HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
            HTTP_X_BOOKING_BUSINESS_ID=str(self.hotel.core_business_id),
        )

        self.assertEqual(response.status_code, 400, response.data)
        error_message = " ".join(response.data["error"])
        self.assertIn(booking.reference, error_message)
        self.assertIn("reserved", error_message)
        conflicts = response.data["data"]["conflict_bookings"]
        self.assertEqual(conflicts[0]["status"], "reserved")
        self.assertEqual(conflicts[0]["booking_status"], Booking.Status.CONFIRMED)

    def test_room_board_exposes_upcoming_and_current_block_state(self):
        room = PhysicalRoom.objects.create(
            hotel=self.hotel,
            room_type=self.room_type,
            room_number="VIP-02",
            ota_enabled=False,
        )
        future_start = self.check_in + timedelta(days=2)
        future_end = future_start + timedelta(days=5)
        block = PhysicalRoomBlock.objects.create(
            physical_room=room,
            start_date=future_start,
            end_date=future_end,
            note="Future VIP hold",
        )
        later_block = PhysicalRoomBlock.objects.create(
            physical_room=room,
            start_date=future_end + timedelta(days=2),
            end_date=future_end + timedelta(days=4),
            note="Later maintenance hold",
        )
        headers = {
            "HTTP_X_BOOKING_ADMIN_KEY": "test-admin-key",
            "HTTP_X_BOOKING_BUSINESS_ID": str(self.hotel.core_business_id),
        }

        today_board = self.client.get("/api/v1/admin/room-board/", {"date": str(self.check_in)}, **headers)
        today_room = next(item for item in today_board.data["data"]["rooms"] if item["id"] == room.id)
        self.assertEqual(today_room["display_status"], "available")
        self.assertFalse(today_room["ota_enabled"])
        self.assertFalse(today_room["is_ota_selected"])
        self.assertEqual(today_room["ota_sale_status"], "not_selected")
        self.assertEqual(today_room["block_status"], "upcoming_block")
        self.assertIsNone(today_room["current_block"])
        self.assertEqual(today_room["upcoming_block"]["id"], block.id)
        self.assertEqual(
            [item["id"] for item in today_room["upcoming_blocks"]],
            [block.id, later_block.id],
        )
        self.assertEqual(today_room["block_timeline"]["days_until_block"], 2)
        self.assertEqual(today_room["block_timeline"]["blocked_days"], 6)

        future_board = self.client.get("/api/v1/admin/room-board/", {"date": str(future_start)}, **headers)
        future_room = next(item for item in future_board.data["data"]["rooms"] if item["id"] == room.id)
        self.assertEqual(future_room["display_status"], "blocked")
        self.assertEqual(future_room["block_status"], "currently_blocked")
        self.assertEqual(future_room["current_block"]["id"], block.id)
        self.assertEqual(
            [item["id"] for item in future_room["upcoming_blocks"]],
            [later_block.id],
        )

        detail = self.client.get(
            f"/api/v1/admin/physical-rooms/{room.id}/",
            {"date": str(self.check_in)},
            **headers,
        )
        self.assertEqual(detail.status_code, 200, detail.data)
        self.assertEqual(
            [item["id"] for item in detail.data["data"]["upcoming_blocks"]],
            [block.id, later_block.id],
        )

    def test_check_in_form_accepts_deposit_then_remaining_balance_payment(self):
        booking, _ = create_booking(self.payload())
        headers = {
            "HTTP_X_BOOKING_ADMIN_KEY": "test-admin-key",
            "HTTP_X_BOOKING_BUSINESS_ID": str(self.hotel.core_business_id),
        }
        deposit = self.client.post(
            f"/api/v1/admin/bookings/{booking.id}/payment/",
            {
                "payment_type": "deposit",
                "provider": "cash",
                "amount": "50000.00",
                "provider_reference": "DEP-001",
                "status": "paid",
            },
            format="json",
            **headers,
        )
        self.assertEqual(deposit.status_code, 201, deposit.data)
        self.assertEqual(deposit.data["data"]["payment_type"], "deposit")

        form = self.client.get(f"/api/v1/admin/bookings/{booking.id}/check-in-form/", **headers)
        self.assertEqual(form.status_code, 200, form.data)
        summary = form.data["data"]["payment_summary"]
        self.assertEqual(summary["amount_paid"], Decimal("50000.00"))
        self.assertEqual(summary["amount_due"], booking.grand_total - Decimal("50000.00"))
        self.assertEqual(summary["payment_status"], "partially_paid")

        overpayment = self.client.post(
            f"/api/v1/admin/bookings/{booking.id}/payment/",
            {"payment_type": "deposit", "provider": "cash", "amount": str(booking.grand_total)},
            format="json",
            **headers,
        )
        self.assertEqual(overpayment.status_code, 400, overpayment.data)

        balance = self.client.post(
            f"/api/v1/admin/bookings/{booking.id}/payment/",
            {"payment_type": "balance", "provider": "cash", "provider_reference": "BAL-001"},
            format="json",
            **headers,
        )
        self.assertEqual(balance.status_code, 201, balance.data)
        self.assertEqual(balance.data["data"]["payment_type"], "balance")
        booking.refresh_from_db()
        self.assertEqual(booking.amount_paid, booking.grand_total)

        refreshed = self.client.get(f"/api/v1/admin/bookings/{booking.id}/check-in-form/", **headers)
        self.assertEqual(refreshed.data["data"]["payment_summary"]["amount_due"], Decimal("0"))
        self.assertEqual(refreshed.data["data"]["payment_summary"]["payment_status"], "paid")

    def test_check_in_additions_update_partially_paid_original_invoice(self):
        add_on = AddOn.objects.create(
            hotel=self.hotel,
            code="deposit-addition",
            name="Deposit Addition",
            pricing_unit=AddOn.PricingUnit.PER_BOOKING,
            price=Decimal("30000"),
            currency="MMK",
        )
        booking = create_admin_reservation({
            **self.payload(),
            "source": Booking.Source.PMS,
            "payment": {
                "payment_type": Payment.Type.DEPOSIT,
                "provider": Payment.Provider.CASH,
                "status": Payment.Status.PAID,
                "amount": Decimal("50000"),
            },
        })
        original_invoice = booking.invoices.get(invoice_type=Invoice.Type.ROOM_BOOKING)
        original_payment_id = booking.payments.get().id

        response = self.client.patch(
            f"/api/v1/admin/bookings/{booking.id}/check-in-form/",
            {"add_ons": [{"add_on_id": add_on.id, "quantity": 1, "configuration": {}}]},
            format="json",
            HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
            HTTP_X_BOOKING_BUSINESS_ID=str(self.hotel.core_business_id),
        )

        self.assertEqual(response.status_code, 200, response.data)
        booking.refresh_from_db()
        original_invoice.refresh_from_db()
        self.assertEqual(booking.payments.count(), 1)
        self.assertEqual(booking.payments.get().id, original_payment_id)
        self.assertEqual(booking.invoices.count(), 1)
        self.assertEqual(original_invoice.total, booking.grand_total)
        self.assertEqual(original_invoice.balance, booking.grand_total - Decimal("50000"))
        self.assertEqual(original_invoice.status, Invoice.Status.PARTIALLY_PAID)

        balance = self.client.post(
            f"/api/v1/admin/bookings/{booking.id}/payment/",
            {"payment_type": "balance", "provider": "cash"},
            format="json",
            HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
            HTTP_X_BOOKING_BUSINESS_ID=str(self.hotel.core_business_id),
        )
        self.assertEqual(balance.status_code, 201, balance.data)
        self.assertEqual(booking.payments.count(), 2)
        self.assertEqual(
            booking.payments.values_list("invoice_id", flat=True).distinct().count(),
            1,
        )

    def test_check_in_additions_create_supplemental_invoice_after_full_payment(self):
        add_on = AddOn.objects.create(
            hotel=self.hotel,
            code="paid-addition",
            name="Paid Addition",
            pricing_unit=AddOn.PricingUnit.PER_BOOKING,
            price=Decimal("30000"),
            currency="MMK",
        )
        booking = create_admin_reservation({
            **self.payload(),
            "source": Booking.Source.PMS,
            "payment": {
                "payment_type": Payment.Type.FULL_PAYMENT,
                "provider": Payment.Provider.CASH,
                "status": Payment.Status.PAID,
            },
        })
        original_invoice = booking.invoices.get(invoice_type=Invoice.Type.ROOM_BOOKING)
        original_total = original_invoice.total
        original_payment_id = booking.payments.get().id

        response = self.client.patch(
            f"/api/v1/admin/bookings/{booking.id}/check-in-form/",
            {"add_ons": [{"add_on_id": add_on.id, "quantity": 1, "configuration": {}}]},
            format="json",
            HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
            HTTP_X_BOOKING_BUSINESS_ID=str(self.hotel.core_business_id),
        )

        self.assertEqual(response.status_code, 200, response.data)
        booking.refresh_from_db()
        original_invoice.refresh_from_db()
        supplemental = booking.invoices.exclude(pk=original_invoice.pk).get()
        self.assertEqual(original_invoice.status, Invoice.Status.PAID)
        self.assertEqual(original_invoice.total, original_total)
        self.assertEqual(supplemental.invoice_type, Invoice.Type.EXTRA_SERVICE)
        self.assertEqual(supplemental.total, Decimal("30000"))
        self.assertEqual(supplemental.balance, Decimal("30000"))
        self.assertEqual(booking.payments.get().id, original_payment_id)
        self.assertEqual(response.data["data"]["payment_summary"]["amount_due"], Decimal("30000"))

        balance = self.client.post(
            f"/api/v1/admin/bookings/{booking.id}/payment/",
            {"payment_type": "balance", "provider": "cash"},
            format="json",
            HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
            HTTP_X_BOOKING_BUSINESS_ID=str(self.hotel.core_business_id),
        )
        self.assertEqual(balance.status_code, 201, balance.data)
        self.assertEqual(balance.data["data"]["invoice"], supplemental.id)
        supplemental.refresh_from_db()
        self.assertEqual(supplemental.status, Invoice.Status.PAID)

        detail = self.client.get(
            f"/api/v1/admin/bookings/{booking.id}/",
            HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
            HTTP_X_BOOKING_BUSINESS_ID=str(self.hotel.core_business_id),
        )
        self.assertEqual(detail.status_code, 200, detail.data)
        self.assertEqual(len(detail.data["data"]["invoices"]), 2)
        for invoice_data in detail.data["data"]["invoices"]:
            self.assertTrue({
                "id", "invoice_number", "invoice_type", "status", "currency",
                "lines", "receipts", "subtotal", "tax_total", "discount_total",
                "total", "paid_amount", "balance", "payment_breakdown",
                "invoice_details", "charge_groups", "invoice_pdf_url", "is_closed",
                "issued_at", "created_at", "updated_at", "booking",
            }.issubset(invoice_data.keys()))

    def test_check_in_meal_plan_reuses_open_invoice_with_manual_charges(self):
        meal_plan = MealPlan.objects.create(
            hotel=self.hotel,
            core_meal_plan_id=99002,
            name="Dinner Package",
            plan_type=MealPlan.PlanType.PACKAGE,
            local_base_price=Decimal("15000"),
            foreign_base_price=Decimal("20000"),
        )
        booking = create_admin_reservation({
            **self.payload(),
            "source": Booking.Source.PMS,
            "payment": {
                "payment_type": Payment.Type.FULL_PAYMENT,
                "provider": Payment.Provider.CASH,
                "status": Payment.Status.PAID,
            },
        })
        headers = {
            "HTTP_X_BOOKING_ADMIN_KEY": "test-admin-key",
            "HTTP_X_BOOKING_BUSINESS_ID": str(self.hotel.core_business_id),
        }

        manual_response = self.client.patch(
            f"/api/v1/admin/bookings/{booking.id}/check-in-form/",
            {
                "invoice_adjustments": {
                    "charges": [{"description": "Test", "amount": "25000"}],
                },
            },
            format="json",
            **headers,
        )
        self.assertEqual(manual_response.status_code, 200, manual_response.data)
        editable = booking.invoices.get(
            charge_scope=Invoice.ChargeScope.PMS,
            status=Invoice.Status.OPEN,
        )

        room = booking.rooms.select_related("room_type", "rate_plan").get()
        response = self.client.patch(
            f"/api/v1/admin/bookings/{booking.id}/check-in-form/",
            {
                "rooms": [{
                    "core_room_type_id": room.room_type.core_room_type_id,
                    "rate_plan_id": room.rate_plan_id,
                    "meal_plan_ids": [meal_plan.id],
                    "quantity": room.quantity,
                    "adults": room.adults,
                    "children": room.children,
                    "extra_beds": room.extra_beds,
                }],
            },
            format="json",
            **headers,
        )

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(
            booking.invoices.filter(
                charge_scope=Invoice.ChargeScope.PMS,
                status__in=[Invoice.Status.OPEN, Invoice.Status.PARTIALLY_PAID],
            ).count(),
            1,
        )
        editable.refresh_from_db()
        self.assertTrue(editable.lines.filter(
            metadata__line_type="meal_plan",
            metadata__meal_plan_id=meal_plan.id,
        ).exists())
        self.assertEqual(
            editable.lines.get(metadata__line_type="manual_charge").description,
            "Test",
        )
        self.assertEqual(
            editable.charge_snapshot["manual_adjustments"]["input"]["charges"],
            [{"description": "Test", "amount": "25000.00"}],
        )

    def test_check_in_form_updates_reservation_dates_capacity_and_guests(self):
        room = PhysicalRoom.objects.create(hotel=self.hotel, room_type=self.room_type, room_number="303-U")
        self.room_type.extra_bed_local_mmk_price = Decimal("10000")
        self.room_type.save(update_fields=["extra_bed_local_mmk_price"])
        add_on = AddOn.objects.create(
            hotel=self.hotel,
            code="check-in-service",
            name="Check-in Service",
            pricing_unit=AddOn.PricingUnit.PER_BOOKING,
            price=Decimal("30000"),
            currency="MMK",
        )
        booking = create_admin_reservation({
            **self.payload(),
            "source": Booking.Source.PMS,
            "rooms": [{
                "core_room_type_id": self.room_type.core_room_type_id,
                "rate_plan_id": self.rate_plan.id,
                "quantity": 1,
                "adults": 1,
                "children": 0,
                "extra_beds": 0,
                "physical_room_ids": [room.id],
            }],
        })
        primary = booking.guests.get(is_primary=True)
        headers = {
            "HTTP_X_BOOKING_ADMIN_KEY": "test-admin-key",
            "HTTP_X_BOOKING_BUSINESS_ID": str(self.hotel.core_business_id),
        }
        new_check_out = self.check_out + timedelta(days=1)

        response = self.client.patch(
            f"/api/v1/admin/bookings/{booking.id}/check-in-form/",
            {
                "check_in": str(self.check_in),
                "check_out": str(new_check_out),
                "adults": 2,
                "children": 1,
                "extra_beds": 1,
                "add_ons": [{"add_on_id": add_on.id, "quantity": 1, "configuration": {}}],
                "contact_name": "Updated Contact",
                "guests": [
                    {"id": primary.id, "name": "Updated Primary", "identity_number": "NRC-1", "is_primary": True},
                    {"name": "Second Guest", "identity_number": "PP-2"},
                ],
            },
            format="json",
            **headers,
        )

        self.assertEqual(response.status_code, 200, response.data)
        booking.refresh_from_db()
        booking_room = booking.rooms.get()
        self.assertEqual(booking.check_out, new_check_out)
        self.assertEqual(booking.contact_name, "Updated Contact")
        self.assertEqual(booking_room.adults, 2)
        self.assertEqual(booking_room.children, 1)
        self.assertEqual(booking_room.extra_beds, 1)
        self.assertEqual(booking_room.nights.count(), 3)
        self.assertEqual(response.data["data"]["payment_summary"]["room_total"], Decimal("270000"))
        self.assertEqual(response.data["data"]["payment_summary"]["add_on_total"], Decimal("30000"))
        self.assertEqual(response.data["data"]["payment_summary"]["grand_total"], Decimal("300000"))
        self.assertEqual(response.data["data"]["payment_summary"]["amount_due"], Decimal("300000"))
        self.assertEqual(booking_room.assignments.get().physical_room, room)
        self.assertEqual(booking.guests.count(), 2)
        self.assertTrue(booking.guests.filter(name="Updated Primary", identity_number="NRC-1").exists())
        self.assertTrue(booking.guests.filter(name="Second Guest", identity_number="PP-2").exists())
        invoice = booking.invoices.get(invoice_type=Invoice.Type.ROOM_BOOKING)
        self.assertEqual(invoice.total, Decimal("300000"))
        self.assertEqual(invoice.lines.count(), 3)
        self.assertEqual(invoice.lines.get(metadata__line_type='extra_bed').total, Decimal('30000'))

    def test_check_in_form_keeps_booked_nightly_price_after_core_rate_change(self):
        booking = create_admin_reservation({
            **self.payload(),
            "source": Booking.Source.PMS,
        })
        booked_total = booking.grand_total
        booked_unit_prices = list(
            booking.rooms.get().nights.order_by("stay_date").values_list("unit_price", flat=True)
        )
        booking.amount_paid = booked_total
        booking.save(update_fields=["amount_paid"])

        # Simulate a later room-price sync from Core.
        self.rate_plan.base_price = Decimal("500")
        self.rate_plan.save(update_fields=["base_price"])

        response = self.client.patch(
            f"/api/v1/admin/bookings/{booking.id}/check-in-form/",
            {"contact_name": "Same Reservation Guest"},
            format="json",
            HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
            HTTP_X_BOOKING_BUSINESS_ID=str(self.hotel.core_business_id),
        )

        self.assertEqual(response.status_code, 200, response.data)
        booking.refresh_from_db()
        self.assertEqual(booking.grand_total, booked_total)
        self.assertEqual(
            list(booking.rooms.get().nights.order_by("stay_date").values_list("unit_price", flat=True)),
            booked_unit_prices,
        )

    def test_check_in_form_ignores_payment_when_balance_is_zero(self):
        booking = create_admin_reservation({
            **self.payload(),
            "source": Booking.Source.PMS,
        })
        record_payment(booking, {
            "provider": "cash",
            "amount": booking.grand_total,
            "status": Payment.Status.PAID,
        }, auto_assign=False)
        payment_count = booking.payments.count()

        # A later Core price change must not turn a repeated payment payload into
        # an error when this reservation's snapshotted invoice is already paid.
        self.rate_plan.base_price = Decimal("111500")
        self.rate_plan.save(update_fields=["base_price"])
        response = self.client.patch(
            f"/api/v1/admin/bookings/{booking.id}/check-in-form/",
            {
                "contact_name": "Paid Reservation Guest",
                "payment": {
                    "payment_type": "full_payment",
                    "provider": "cash",
                    "status": "paid",
                },
            },
            format="json",
            HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
            HTTP_X_BOOKING_BUSINESS_ID=str(self.hotel.core_business_id),
        )

        self.assertEqual(response.status_code, 200, response.data)
        booking.refresh_from_db()
        self.assertEqual(booking.payments.count(), payment_count)
        self.assertEqual(response.data["data"]["payment_summary"]["amount_due"], Decimal("0"))

    def test_check_in_form_rejects_reducing_a_fully_paid_invoice(self):
        booking = create_admin_reservation({
            **self.payload(),
            "source": Booking.Source.PMS,
            "rooms": [{
                "core_room_type_id": self.room_type.core_room_type_id,
                "rate_plan_id": self.rate_plan.id,
                "quantity": 2,
                "adults": 2,
                "children": 0,
            }],
        })
        original_total = booking.grand_total
        record_payment(booking, {
            "payment_type": Payment.Type.FULL_PAYMENT,
            "provider": Payment.Provider.CASH,
            "amount": original_total,
            "status": Payment.Status.PAID,
        }, auto_assign=False)

        response = self.client.patch(
            f"/api/v1/admin/bookings/{booking.id}/check-in-form/",
            {
                "rooms": [{
                    "core_room_type_id": self.room_type.core_room_type_id,
                    "rate_plan_id": self.rate_plan.id,
                    "quantity": 1,
                    "adults": 1,
                    "children": 0,
                }],
                "payment": {
                    "payment_type": "full_payment",
                    "provider": "cash",
                    "status": "paid",
                },
            },
            format="json",
            HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
            HTTP_X_BOOKING_BUSINESS_ID=str(self.hotel.core_business_id),
        )

        self.assertEqual(response.status_code, 400, response.data)
        booking.refresh_from_db()
        self.assertEqual(booking.grand_total, original_total)
        self.assertEqual(booking.rooms.get().quantity, 2)
        self.assertEqual(booking.payments.count(), 1)
        self.assertEqual(booking.amount_paid, original_total)

    def test_check_in_form_accepts_multi_room_payment_and_photo_multipart_fields(self):
        first_room = PhysicalRoom.objects.create(
            hotel=self.hotel, room_type=self.room_type, room_number="CHECKIN-MULTI-1",
        )
        second_room = PhysicalRoom.objects.create(
            hotel=self.hotel, room_type=self.room_type, room_number="CHECKIN-MULTI-2",
        )
        booking = create_admin_reservation({
            **self.payload(),
            "source": Booking.Source.PMS,
            "rooms": [{
                "core_room_type_id": self.room_type.core_room_type_id,
                "rate_plan_id": self.rate_plan.id,
                "quantity": 1,
                "adults": 1,
                "children": 0,
                "physical_room_ids": [first_room.id],
            }],
        })
        headers = {
            "HTTP_X_BOOKING_ADMIN_KEY": "test-admin-key",
            "HTTP_X_BOOKING_BUSINESS_ID": str(self.hotel.core_business_id),
        }

        response = self.client.patch(
            f"/api/v1/admin/bookings/{booking.id}/check-in-form/",
            {
                "workflow": "direct_check_in",
                "check_in": str(self.check_in),
                "check_out": str(self.check_out),
                "contact_name": "Mg Mg",
                "contact_phone": "091111111",
                "guest_market": "local",
                "adults": "4",
                "children": "0",
                "rooms[0][physical_room_id]": str(first_room.id),
                "rooms[0][rate_plan_id]": str(self.rate_plan.id),
                "rooms[0][extra_beds]": "0",
                "rooms[0][breakfast_selected]": "false",
                "room[0][preferences][preference_standard]": "twin_bed",
                "room[0][preferences][smoking_type]": "non_smoking",
                "rooms[1][physical_room_id]": str(second_room.id),
                "rooms[1][rate_plan_id]": str(self.rate_plan.id),
                "rooms[1][extra_beds]": "0",
                "guest[0][name]": "Mg Mg",
                "guest[0][is_primary]": "true",
                "guest[0][photo]": SimpleUploadedFile(
                    "identity.jpg", b"identity-photo", content_type="image/jpeg",
                ),
                "payment[payment_type]": "full_payment",
                "payment[provider]": "cash",
                "payment[status]": "paid",
            },
            format="multipart",
            **headers,
        )

        self.assertEqual(response.status_code, 200, response.data)
        booking.refresh_from_db()
        self.assertEqual(booking.rooms.count(), 2)
        self.assertEqual(sum(booking.rooms.values_list("adults", flat=True)), 4)
        self.assertEqual(sum(booking.rooms.values_list("children", flat=True)), 0)
        first_booking_room = booking.rooms.get(assignments__physical_room=first_room)
        self.assertEqual(
            first_booking_room.preference_snapshot["requested"],
            {"preference_standard": "twin_bed", "smoking_type": "non_smoking"},
        )
        self.assertEqual(
            set(RoomAssignment.objects.filter(booking_room__booking=booking).values_list(
                "physical_room_id", flat=True,
            )),
            {first_room.id, second_room.id},
        )
        self.assertEqual(booking.amount_paid, booking.grand_total)
        self.assertTrue(booking.payments.filter(
            payment_type=Payment.Type.FULL_PAYMENT,
            provider=Payment.Provider.CASH,
            status=Payment.Status.PAID,
        ).exists())
        self.assertTrue(booking.guests.get(is_primary=True).identity_documents.filter(
            document_type=GuestIdentityDocument.DocumentType.IDENTITY_PHOTO,
        ).exists())

    def test_check_in_partial_room_update_preserves_ota_room_occupancy(self):
        self.room_type.breakfast_plan_type = RoomType.BreakfastPlanType.INCLUDED_IN_ROOM_PRICE
        self.room_type.save(update_fields=["breakfast_plan_type"])
        self.hotel.ota_invoice_charges = {
            "service_charges": [],
            "taxes": [{
                "title": "Guest Tax",
                "mode": "fixed",
                "value": "1500.00",
                "calculation_basis": "per_guest_per_night",
            }],
        }
        self.hotel.save(update_fields=["ota_invoice_charges"])
        first_physical_room = PhysicalRoom.objects.create(
            hotel=self.hotel,
            room_type=self.room_type,
            room_number="OTA-PARTIAL-OCCUPANCY-1",
        )
        second_physical_room = PhysicalRoom.objects.create(
            hotel=self.hotel,
            room_type=self.room_type,
            room_number="OTA-PARTIAL-OCCUPANCY-2",
        )
        payload = self.payload()
        payload["rooms"] = [
            {
                "core_room_type_id": self.room_type.core_room_type_id,
                "rate_plan_id": self.rate_plan.id,
                "quantity": 1,
                "adults": 1,
                "children": 0,
            },
            {
                "core_room_type_id": self.room_type.core_room_type_id,
                "rate_plan_id": self.rate_plan.id,
                "quantity": 1,
                "adults": 1,
                "children": 0,
            },
        ]
        booking, _ = create_booking(payload)
        record_payment(booking, {
            "provider": "cash",
            "amount": booking.grand_total,
            "status": Payment.Status.PAID,
        })
        booking.refresh_from_db()
        original_total = booking.grand_total

        response = self.client.patch(
            f"/api/v1/admin/bookings/{booking.id}/check-in-form/",
            {
                # The legacy top-level value represents only one room and
                # must not collapse the total occupancy from two adults to one.
                "adults": "1",
                "children": "0",
                "room[0][physical_room_id]": str(first_physical_room.id),
                "room[0][rate_plan_id]": str(self.rate_plan.id),
                "room[0][breakfast_selected]": "true",
                "room[0][preferences][preference_standard]": "large_bed",
                "room[0][preferences][smoking_type]": "non_smoking",
                "room[1][physical_room_id]": str(second_physical_room.id),
                "room[1][rate_plan_id]": str(self.rate_plan.id),
                "room[1][breakfast_selected]": "true",
                "room[1][preferences][preference_standard]": "large_bed",
                "room[1][preferences][smoking_type]": "non_smoking",
            },
            format="multipart",
            HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
            HTTP_X_BOOKING_BUSINESS_ID=str(self.hotel.core_business_id),
        )

        self.assertEqual(response.status_code, 200, response.data)
        booking.refresh_from_db()
        booking_rooms = list(booking.rooms.order_by("id"))
        self.assertEqual([room.adults for room in booking_rooms], [1, 1])
        self.assertEqual([room.children for room in booking_rooms], [0, 0])
        self.assertEqual(booking.grand_total, original_total)
        self.assertEqual(booking.amount_paid, original_total)

    def test_stay_bill_lists_separate_invoices_and_receipts(self):
        booking, _ = create_booking(self.payload())
        headers = {
            "HTTP_X_BOOKING_ADMIN_KEY": "test-admin-key",
            "HTTP_X_BOOKING_BUSINESS_ID": str(self.hotel.core_business_id),
        }
        created = self.client.post(
            f"/api/v1/admin/bookings/{booking.id}/invoices/",
            {
                "invoice_type": "extra_service",
                "lines": [{"description": "Laundry", "quantity": "2", "unit_price": "5000"}],
                "tax_total": "500",
                "discount_total": "0",
                "note": "Laundry service",
            },
            format="json",
            **headers,
        )
        self.assertEqual(created.status_code, 201, created.data)
        extra_invoice_id = created.data["data"]["id"]

        paid = self.client.post(
            f"/api/v1/admin/bookings/{booking.id}/payment/",
            {
                "invoice_id": extra_invoice_id,
                "payment_type": "full_payment",
                "provider": "cash",
                "status": "paid",
            },
            format="json",
            **headers,
        )
        self.assertEqual(paid.status_code, 201, paid.data)
        self.assertEqual(paid.data["data"]["amount"], 10500.0)

        admin_bill = self.client.get(f"/api/v1/admin/bookings/{booking.id}/stay-bill/", **headers)
        booking.refresh_from_db()
        self.assertEqual(admin_bill.status_code, 200, admin_bill.data)
        self.assertEqual(admin_bill.data["data"]["booking_code"], booking.booking_code)
        self.assertEqual(len(admin_bill.data["data"]["invoices"]), 2)
        extra = next(item for item in admin_bill.data["data"]["invoices"] if item["id"] == extra_invoice_id)
        self.assertEqual(extra["booking_code"], booking.booking_code)
        self.assertEqual(extra["status"], Invoice.Status.PAID)
        self.assertEqual(len(extra["receipts"]), 1)

        public_bill = self.client.get(f"/api/v1/public/bookings/{booking.public_token}/stay-bill/")
        self.assertEqual(public_bill.status_code, 200, public_bill.data)
        self.assertEqual(public_bill.data["data"]["booking_code"], booking.booking_code)
        self.assertEqual(len(public_bill.data["data"]["invoices"]), 2)
        room_invoice = next(
            item
            for item in public_bill.data["data"]["invoices"]
            if item["invoice_type"] == Invoice.Type.ROOM_BOOKING
        )
        details = room_invoice["invoice_details"]
        self.assertEqual(details["hotel"]["name"], self.hotel.name)
        self.assertEqual(details["guest_name"], "Myo Myo")
        self.assertEqual(details["contact_number"], "09112233445")
        self.assertEqual(details["check_in"], self.check_in.isoformat())
        self.assertEqual(details["check_out"], self.check_out.isoformat())
        self.assertEqual(details["room_charge_total"], "320000.00")
        self.assertEqual(details["grand_total"], "320000.00")
        self.assertEqual(details["amount_paid"], "0.00")
        self.assertEqual(details["amount_due"], "320000.00")

    def test_check_in_form_updates_same_partially_paid_pms_invoice_with_manual_items(self):
        payload = {**self.payload(), "source": "pms"}
        booking, _ = create_booking(payload)
        invoice = booking.invoices.get(invoice_type=Invoice.Type.ROOM_BOOKING)
        record_payment(booking, {
            "invoice_id": invoice.id,
            "payment_type": Payment.Type.DEPOSIT,
            "provider": Payment.Provider.CASH,
            "amount": Decimal("1000"),
            "status": Payment.Status.PAID,
        }, auto_assign=False)
        invoice.refresh_from_db()
        self.assertEqual(invoice.status, Invoice.Status.PARTIALLY_PAID)
        headers = {
            "HTTP_X_BOOKING_ADMIN_KEY": "test-admin-key",
            "HTTP_X_BOOKING_BUSINESS_ID": str(self.hotel.core_business_id),
        }

        response = self.client.patch(
            f"/api/v1/admin/bookings/{booking.id}/check-in-form/",
            {
                "invoice_adjustments[charges][0][description]": "Airport Taxi",
                "invoice_adjustments[charges][0][amount]": "10000",
                "invoice_adjustments[charges][1][description]": "",
                "invoice_adjustments[charges][1][amount]": "99999",
                "invoice_adjustments[discount][mode]": "fixed",
                "invoice_adjustments[discount][value]": "5000",
                "invoice_adjustments[adjustment][operation]": "add",
                "invoice_adjustments[adjustment][mode]": "fixed",
                "invoice_adjustments[adjustment][value]": "2000",
                "invoice_adjustments[adjustment][description]": "Manual Adjustment",
                "invoice_adjustments[taxes][0][description]": "Tourism Tax",
                "invoice_adjustments[taxes][0][amount]": "1000",
                "invoice_adjustments[taxes][1][description]": "null",
                "invoice_adjustments[taxes][1][amount]": "99999",
            },
            format="multipart",
            **headers,
        )

        self.assertEqual(response.status_code, 200, response.data)
        invoice.refresh_from_db()
        booking.refresh_from_db()
        self.assertEqual(response.data["data"]["invoice"]["id"], str(invoice.id))
        self.assertEqual(invoice.status, Invoice.Status.PARTIALLY_PAID)
        self.assertEqual(invoice.subtotal, Decimal("332000"))
        self.assertEqual(invoice.discount_total, Decimal("5000"))
        self.assertEqual(invoice.tax_total, Decimal("1000"))
        self.assertEqual(invoice.total, Decimal("328000"))
        self.assertEqual(invoice.balance, Decimal("327000"))
        self.assertEqual(booking.grand_total, Decimal("328000"))
        self.assertEqual(
            booking.invoices.filter(
                charge_scope=Invoice.ChargeScope.PMS,
                status__in=[Invoice.Status.OPEN, Invoice.Status.PARTIALLY_PAID],
            ).count(),
            1,
        )
        self.assertEqual(
            invoice.lines.get(metadata__line_type="manual_charge").description,
            "Airport Taxi",
        )
        self.assertEqual(
            invoice.charge_snapshot["manual_adjustments"]["adjustment_amount"],
            "2000.00",
        )
        stored_adjustments = invoice.charge_snapshot["manual_adjustments"]["input"]
        self.assertEqual(
            stored_adjustments["charges"],
            [{"description": "Airport Taxi", "amount": "10000.00"}],
        )
        self.assertEqual(
            stored_adjustments["taxes"],
            [{"description": "Tourism Tax", "amount": "1000.00"}],
        )
        detail = self.client.get(
            f"/api/v1/admin/bookings/{booking.id}/",
            **headers,
        )
        self.assertEqual(detail.status_code, 200, detail.data)
        self.assertEqual(
            detail.data["data"]["invoice_adjustments"],
            {
                "charges": [{"description": "Airport Taxi", "amount": 10000.0}],
                "discount": {"mode": "fixed", "value": 5000.0},
                "adjustment": {
                    "operation": "add",
                    "mode": "fixed",
                    "value": 2000.0,
                    "description": "Manual Adjustment",
                },
                "taxes": [{"description": "Tourism Tax", "amount": 1000.0}],
            },
        )
        invoice_data = next(
            item for item in detail.data["data"]["invoices"]
            if item["id"] == str(invoice.id)
        )
        groups = invoice_data["charge_groups"]
        self.assertEqual(invoice_data["subtotal"], 327000.0)
        self.assertEqual(groups["subtotal"], 327000.0)
        self.assertEqual(
            invoice_data["charge_snapshot"]["manual_adjustments"]["input"]
            ["discount"]["value"],
            5000.0,
        )
        self.assertEqual(
            invoice_data["charge_snapshot"]["manual_adjustments"]
            ["manual_charge_total"],
            10000.0,
        )
        self.assertEqual(
            [item["description"] for item in groups["additional_charges"]["manual_charges"]["lines"]],
            ["Airport Taxi"],
        )
        self.assertIsNone(
            groups["additional_charges"]["manual_charges"]["lines"][0]["title"]
        )
        self.assertEqual(groups["discount"]["amount"], 5000.0)
        self.assertEqual(groups["adjustment"]["amount"], 2000.0)
        self.assertEqual(groups["service_charges"]["total"], 0.0)
        self.assertEqual(
            groups["taxes"]["lines"][-1]["title"],
            "Tourism Tax",
        )
        self.assertTrue(groups["taxes"]["lines"][-1]["manual"])

        preserved = self.client.patch(
            f"/api/v1/admin/bookings/{booking.id}/check-in-form/",
            {"contact_name": "Updated PMS Guest"},
            format="multipart",
            **headers,
        )
        self.assertEqual(preserved.status_code, 200, preserved.data)
        invoice.refresh_from_db()
        self.assertEqual(invoice.total, Decimal("328000"))
        self.assertEqual(
            invoice.lines.get(metadata__line_type="manual_charge").description,
            "Airport Taxi",
        )

    def test_partially_paid_invoice_reprices_configured_charges_after_manual_charge(self):
        self.hotel.pms_invoice_charges = {
            "service_charges": [{
                "title": "Service Charge",
                "mode": "fixed",
                "value": "500.00",
                "calculation_basis": "per_room_per_night",
            }],
            "taxes": [{
                "title": "Tax",
                "mode": "percentage",
                "value": "10.00",
            }],
        }
        self.hotel.save(update_fields=["pms_invoice_charges"])
        booking, _ = create_booking({**self.payload(), "source": "pms"})
        invoice = booking.invoices.get(invoice_type=Invoice.Type.ROOM_BOOKING)
        payment = record_payment(booking, {
            "invoice_id": invoice.id,
            "payment_type": Payment.Type.DEPOSIT,
            "provider": Payment.Provider.CASH,
            "amount": Decimal("1000"),
            "status": Payment.Status.PAID,
        }, auto_assign=False)

        response = self.client.patch(
            f"/api/v1/admin/bookings/{booking.id}/check-in-form/",
            {
                "invoice_adjustments[charges][0][description]": "Airport Taxi",
                "invoice_adjustments[charges][0][amount]": "10000",
            },
            format="multipart",
            HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
            HTTP_X_BOOKING_BUSINESS_ID=str(self.hotel.core_business_id),
        )

        self.assertEqual(response.status_code, 200, response.data)
        invoice.refresh_from_db()
        booking.refresh_from_db()
        self.assertEqual(booking.invoices.count(), 1)
        self.assertEqual(booking.payments.count(), 1)
        self.assertEqual(booking.payments.get().id, payment.id)
        self.assertEqual(invoice.subtotal, Decimal("332000.00"))
        self.assertEqual(invoice.tax_total, Decimal("33000.00"))
        self.assertEqual(invoice.total, Decimal("365000.00"))
        self.assertEqual(invoice.paid_amount, Decimal("1000.00"))
        self.assertEqual(invoice.balance, Decimal("364000.00"))
        self.assertEqual(invoice.status, Invoice.Status.PARTIALLY_PAID)
        self.assertEqual(booking.grand_total, Decimal("365000.00"))
        self.assertEqual(
            invoice.lines.get(metadata__line_type="invoice_service_charge").total,
            Decimal("2000.00"),
        )
        serialized = InvoiceSerializer(invoice).data
        details = serialized["invoice_details"]
        self.assertEqual(details["amount_paid"], "1000.00")
        self.assertEqual(details["amount_due"], "364000.00")
        self.assertEqual(
            serialized["latest_receipt_summary"]["invoice_total_at_payment"],
            Decimal("354000.00"),
        )
        self.assertEqual(
            serialized["latest_receipt_summary"]["receipt_id"], str(payment.id)
        )
        self.assertEqual(
            serialized["latest_receipt_summary"]["remaining_balance"],
            Decimal("353000.00"),
        )
        pending = serialized["pending_charge_groups"]
        self.assertEqual(pending['grand_total'], pending['total_additional_charges'] + pending['previous_balance'])
        self.assertEqual(pending["additional_charges"]["total"], Decimal("10000.00"))
        pending_manual_line = pending["additional_charges"]["manual_charges"]["lines"][0]
        self.assertIsNone(pending_manual_line["title"])
        self.assertEqual(pending_manual_line["description"], "Airport Taxi")
        self.assertEqual(pending_manual_line["quantity"], "1")
        current_manual_line = serialized["charge_groups"]["additional_charges"][
            "manual_charges"
        ]["lines"][0]
        self.assertEqual(current_manual_line["quantity"], "1")
        self.assertEqual(pending["service_charges"]["total"], Decimal("0.00"))
        self.assertEqual(pending["taxes"]["total"], Decimal("1000.00"))
        self.assertEqual(pending["total_charges"], Decimal("10000.00"))
        self.assertEqual(pending["subtotal"], Decimal("10000.00"))
        self.assertEqual(pending["total_additional_charges"], Decimal("11000.00"))
        self.assertEqual(serialized["payment_summary"]["amount_due"], Decimal("364000.00"))

        second_payment = record_payment(booking, {
            "invoice_id": invoice.id,
            "payment_type": Payment.Type.BALANCE,
            "provider": Payment.Provider.CASH,
            "amount": Decimal("9000"),
            "status": Payment.Status.PAID,
        }, auto_assign=False)
        invoice.refresh_from_db()
        after_receipt = InvoiceSerializer(invoice).data
        self.assertEqual(
            after_receipt["latest_receipt_summary"]["payment_amount"],
            Decimal("9000.00"),
        )
        self.assertEqual(
            after_receipt["latest_receipt_summary"]["previously_paid"],
            Decimal("1000.00"),
        )
        self.assertEqual(
            after_receipt["pending_charge_groups"]["total_additional_charges"],
            Decimal("0.00"),
        )
        self.assertEqual(
            Decimal(second_payment.receipt_snapshot["pending_charge_groups"]["total_additional_charges"]),
            Decimal("11000.00"),
        )

        receipt_response = self.client.get(
            f"/api/v1/admin/receipts/{second_payment.id}/",
            HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
            HTTP_X_BOOKING_BUSINESS_ID=str(self.hotel.core_business_id),
        )
        self.assertEqual(receipt_response.status_code, 200, receipt_response.data)
        receipt_data = receipt_response.data["data"]
        self.assertEqual(receipt_data["receipt_id"], str(second_payment.id))
        self.assertEqual(receipt_data["receipt_number"], second_payment.receipt_number)
        self.assertEqual(receipt_data["booking"]["id"], str(booking.id))
        self.assertEqual(receipt_data["booking"]["check_in"], self.check_in.isoformat())
        self.assertEqual(receipt_data["booking"]["check_out"], self.check_out.isoformat())
        self.assertEqual(
            receipt_data["hotel"]["core_business_id"],
            self.hotel.core_business_id,
        )
        self.assertEqual(receipt_data["hotel"]["name"], self.hotel.name)
        self.assertEqual(receipt_data["guest"]["name"], "Myo Myo")
        self.assertEqual(receipt_data["invoice"]["id"], str(invoice.id))
        self.assertEqual(
            receipt_data["invoice"]["invoice_number"], invoice.invoice_number
        )
        self.assertEqual(receipt_data["payment_amount"], 9000.0)
        self.assertEqual(receipt_data["amount_due"], 355000.0)
        self.assertEqual(
            receipt_data["pending_charge_groups"]["total_charges"], 10000.0
        )
        self.assertEqual(receipt_data["pending_charge_groups"]["total_additional_charges"], 11000.0)
        self.assertEqual(receipt_data["pending_charge_groups"]["grand_total"], 364000.0)
        self.assertEqual(receipt_data["pending_charge_groups"]["previous_balance"], 353000.0)
        self.assertEqual(
            receipt_data["previous_receipt_summary"]["receipt_number"],
            payment.receipt_number,
        )

        other_hotel = Hotel.objects.create(core_business_id=999001, name="Other Hotel")
        forbidden_response = self.client.get(
            f"/api/v1/admin/receipts/{second_payment.id}/",
            HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
            HTTP_X_BOOKING_BUSINESS_ID=str(other_hotel.core_business_id),
        )
        self.assertEqual(forbidden_response.status_code, 404)
        missing_business_response = self.client.get(
            f"/api/v1/admin/receipts/{second_payment.id}/",
            HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
        )
        self.assertEqual(missing_business_response.status_code, 403)

    def test_pending_groups_expose_removed_meal_plan_as_positive_credit(self):
        booking, _ = create_booking({**self.payload(), "source": "pms"})
        invoice = booking.invoices.get(invoice_type=Invoice.Type.ROOM_BOOKING)
        meal_line = InvoiceLine.objects.create(
            invoice=invoice,
            description="Lunch Test x 1 x 2 Nights",
            quantity=Decimal("1"),
            unit_price=Decimal("2000"),
            total=Decimal("2000"),
            metadata={
                "line_type": "meal_plan",
                "meal_plan_id": 111,
                "room_type_ids": [self.room_type.id],
                "booking_room_ids": [booking.rooms.first().id],
                "display_title": "Lunch Test",
                "display_description": "1 x 2 Nights x MMK 1,000",
            },
        )
        invoice.subtotal += meal_line.total
        invoice.total += meal_line.total
        invoice.save(update_fields=["subtotal", "total", "updated_at"])
        booking.grand_total += meal_line.total
        booking.save(update_fields=["grand_total", "updated_at"])
        record_payment(booking, {
            "invoice_id": invoice.id,
            "payment_type": Payment.Type.DEPOSIT,
            "provider": Payment.Provider.CASH,
            "amount": Decimal("1000"),
            "status": Payment.Status.PAID,
        }, auto_assign=False)

        room_line = invoice.lines.get(metadata__line_type="room")
        room_metadata = dict(room_line.metadata)
        room_metadata["booking_room_id"] = room_metadata["booking_room_id"] + 999
        room_metadata["booking_room_ids"] = [room_metadata["booking_room_id"]]
        room_line.metadata = room_metadata
        room_line.save(update_fields=["metadata"])
        meal_line.delete()
        invoice.subtotal -= Decimal("2000")
        invoice.total -= Decimal("2000")
        invoice.save(update_fields=["subtotal", "total", "updated_at"])
        invoice.refresh_from_db()

        serialized = InvoiceSerializer(invoice).data
        pending = serialized["pending_charge_groups"]
        self.assertEqual(pending['grand_total'], pending['total_additional_charges'] + pending['previous_balance'])
        self.assertEqual(pending["room_charges"]["lines"], [])
        self.assertEqual(pending["additional_charges"]["lines"], [])
        self.assertEqual(pending["total_charges"], Decimal("0"))
        self.assertEqual(pending["subtotal"], Decimal("0"))
        self.assertEqual(pending["total_additional_charges"], Decimal("0"))
        self.assertEqual(pending["credits"]["total"], Decimal("2000"))
        self.assertEqual(pending["credits"]["lines"][0]["title"], "Lunch Test")
        self.assertEqual(
            serialized["payment_summary"]["credit_adjustments_total"],
            Decimal("2000"),
        )

        def assert_no_negative_numbers(value):
            if isinstance(value, dict):
                for item in value.values():
                    assert_no_negative_numbers(item)
            elif isinstance(value, list):
                for item in value:
                    assert_no_negative_numbers(item)
            elif isinstance(value, (int, float, Decimal)):
                self.assertGreaterEqual(value, 0)

        assert_no_negative_numbers(pending)

    def test_pending_groups_keep_additions_and_credits_gross(self):
        self.hotel.pms_invoice_charges = {
            "service_charges": [],
            "taxes": [],
        }
        self.hotel.save(update_fields=["pms_invoice_charges"])
        booking, _ = create_booking({**self.payload(), "source": "pms"})
        invoice = booking.invoices.get(invoice_type=Invoice.Type.ROOM_BOOKING)
        meal_line = InvoiceLine.objects.create(
            invoice=invoice,
            description="Happy Lunch Buffet x 1 x 1 Night",
            quantity=Decimal("1"),
            unit_price=Decimal("15000"),
            total=Decimal("15000"),
            metadata={
                "line_type": "meal_plan",
                "meal_plan_id": 141,
                "room_type_ids": [self.room_type.id],
                "booking_room_ids": [booking.rooms.first().id],
                "display_title": "Happy Lunch Buffet",
                "display_description": "1 x 1 Night x MMK 15,000",
            },
        )
        invoice.subtotal += meal_line.total
        invoice.total += meal_line.total
        invoice.save(update_fields=["subtotal", "total", "updated_at"])
        record_payment(booking, {
            "invoice_id": invoice.id,
            "payment_type": Payment.Type.DEPOSIT,
            "provider": Payment.Provider.CASH,
            "amount": Decimal("100"),
            "status": Payment.Status.PAID,
        }, auto_assign=False)

        meal_line.delete()
        manual_line = InvoiceLine.objects.create(
            invoice=invoice,
            description="Test",
            quantity=Decimal("1"),
            unit_price=Decimal("10000"),
            total=Decimal("10000"),
            metadata={"manual": True, "line_type": "manual_charge"},
        )
        invoice.subtotal = invoice.subtotal - Decimal("15000") + manual_line.total
        invoice.total = invoice.total - Decimal("15000") + manual_line.total
        invoice.save(update_fields=["subtotal", "total", "updated_at"])

        serialized = InvoiceSerializer(invoice).data
        pending = serialized["pending_charge_groups"]
        self.assertEqual(pending['grand_total'], pending['total_additional_charges'] + pending['previous_balance'])
        self.assertEqual(pending["total_charges"], Decimal("10000"))
        self.assertEqual(pending["subtotal"], Decimal("10000"))
        self.assertNotIn("gross_additions_total", pending)
        self.assertEqual(pending["total_additional_charges"], Decimal("10000"))
        self.assertEqual(pending["credits"]["total"], Decimal("15000"))
        self.assertEqual(
            pending["credits"]["lines"][0]["title"],
            "Happy Lunch Buffet",
        )
        self.assertEqual(
            serialized["payment_summary"]["pending_charges_total"],
            Decimal("10000"),
        )
        self.assertEqual(
            serialized["payment_summary"]["credit_adjustments_total"],
            Decimal("15000"),
        )

    def test_pending_groups_ignore_same_meal_plan_representation_update(self):
        booking, _ = create_booking({**self.payload(), "source": "pms"})
        invoice = booking.invoices.get(invoice_type=Invoice.Type.ROOM_BOOKING)
        meal_line = InvoiceLine.objects.create(
            invoice=invoice,
            description="Bf x 1 x 1 Night",
            quantity=Decimal("1"),
            unit_price=Decimal("20000"),
            total=Decimal("20000"),
            metadata={
                "line_type": "meal_plan",
                "meal_plan_id": 62,
                "room_type_ids": [self.room_type.id],
                "booking_room_ids": [booking.rooms.first().id],
                "display_title": "Bf",
                "display_description": "1 x 1 Night x MMK 20,000",
            },
        )
        invoice.subtotal += meal_line.total
        invoice.total += meal_line.total
        invoice.save(update_fields=["subtotal", "total", "updated_at"])
        record_payment(booking, {
            "invoice_id": invoice.id,
            "payment_type": Payment.Type.DEPOSIT,
            "provider": Payment.Provider.CASH,
            "amount": Decimal("1000"),
            "status": Payment.Status.PAID,
        }, auto_assign=False)

        meal_line.description = "Breakfast x 1 x 1 Night"
        meal_line.metadata = {
            "line_type": "breakfast",
            "meal_plan_id": 62,
            "core_meal_plan_id": 52,
            "room_type_ids": [self.room_type.id],
            "booking_room_ids": [booking.rooms.first().id + 999],
            "display_title": "Breakfast",
            "display_description": "1 x 1 Night x MMK 20,000",
        }
        meal_line.save(update_fields=["description", "metadata"])

        pending = InvoiceSerializer(invoice).data["pending_charge_groups"]
        self.assertEqual(pending["additional_charges"]["lines"], [])
        self.assertEqual(pending["additional_charges"]["total"], Decimal("0"))
        self.assertEqual(pending["credits"]["lines"], [])
        self.assertEqual(pending["credits"]["total"], Decimal("0"))
        self.assertEqual(pending["total_charges"], Decimal("0"))
        self.assertEqual(pending["total_additional_charges"], Decimal("0"))

    def test_pending_groups_include_discount_and_adjustment_deltas(self):
        self.hotel.pms_invoice_charges = {
            "service_charges": [],
            "taxes": [],
        }
        self.hotel.save(update_fields=["pms_invoice_charges"])
        booking, _ = create_booking({**self.payload(), "source": "pms"})
        invoice = booking.invoices.get(invoice_type=Invoice.Type.ROOM_BOOKING)
        record_payment(booking, {
            "invoice_id": invoice.id,
            "payment_type": Payment.Type.DEPOSIT,
            "provider": Payment.Provider.CASH,
            "amount": Decimal("1000"),
            "status": Payment.Status.PAID,
        }, auto_assign=False)

        apply_check_in_invoice_adjustments(booking, {
            "charges": [{"description": "Airport Taxi", "amount": Decimal("10000")}],
            "discount": {"mode": "fixed", "value": Decimal("5000")},
            "adjustment": {
                "operation": "add",
                "mode": "fixed",
                "value": Decimal("2000"),
                "description": "Late checkout",
            },
            "taxes": [],
        })
        invoice.refresh_from_db()

        pending = InvoiceSerializer(invoice).data["pending_charge_groups"]
        self.assertEqual(pending["total_charges"], Decimal("10000"))
        self.assertEqual(pending["discount"], {
            "mode": "fixed",
            "value": Decimal("5000"),
            "amount": Decimal("5000"),
            "change": "increased",
        })
        self.assertEqual(pending["adjustment"], {
            "operation": "add",
            "mode": "fixed",
            "value": Decimal("2000"),
            "description": "Late checkout",
            "amount": Decimal("2000"),
            "change": "increased",
        })
        self.assertEqual(pending["subtotal"], Decimal("7000"))
        self.assertEqual(pending["total_additional_charges"], Decimal("7000"))
        self.assertEqual(pending["credits"]["total"], Decimal("0"))

    def test_pending_credits_keep_discount_and_adjustment_sources(self):
        self.hotel.pms_invoice_charges = {
            "service_charges": [],
            "taxes": [],
        }
        self.hotel.save(update_fields=["pms_invoice_charges"])
        booking, _ = create_booking({**self.payload(), "source": "pms"})
        invoice = booking.invoices.get(invoice_type=Invoice.Type.ROOM_BOOKING)
        record_payment(booking, {
            "invoice_id": invoice.id,
            "payment_type": Payment.Type.DEPOSIT,
            "provider": Payment.Provider.CASH,
            "amount": Decimal("1000"),
            "status": Payment.Status.PAID,
        }, auto_assign=False)

        apply_check_in_invoice_adjustments(booking, {
            "charges": [],
            "discount": {"mode": "fixed", "value": Decimal("5000")},
            "adjustment": {
                "operation": "subtract",
                "mode": "fixed",
                "value": Decimal("2000"),
                "description": "Guest compensation",
            },
            "taxes": [],
        })
        invoice.refresh_from_db()

        pending = InvoiceSerializer(invoice).data["pending_charge_groups"]
        self.assertEqual(pending["total_additional_charges"], Decimal("0"))
        self.assertEqual(pending["credits"]["total"], Decimal("7000"))
        self.assertEqual(
            [(line["source_type"], line["title"], line["amount"])
             for line in pending["credits"]["lines"]],
            [
                ("discount", "Discount", Decimal("5000")),
                ("adjustment", "Guest compensation", Decimal("2000")),
            ],
        )

    def test_meal_plan_replacement_refreshes_invoice_percentage_charge_snapshot(self):
        self.hotel.pms_invoice_charges = {
            "service_charges": [{
                "title": "Service Charge",
                "mode": "percentage",
                "value": "10.00",
            }],
            "taxes": [{
                "title": "Tax",
                "mode": "percentage",
                "value": "10.00",
            }],
        }
        self.hotel.save(update_fields=["pms_invoice_charges"])
        old_plan = MealPlan.objects.create(
            hotel=self.hotel,
            core_meal_plan_id=92001,
            name="Lunch Test",
            local_base_price=Decimal("1000"),
        )
        new_plan = MealPlan.objects.create(
            hotel=self.hotel,
            core_meal_plan_id=92002,
            name="Other Meal Plan",
            local_base_price=Decimal("2000"),
        )
        payload = {**self.payload(), "source": "pms"}
        payload["rooms"] = [{
            **payload["rooms"][0],
            "extra_beds": 0,
            "meal_plan_id": old_plan.id,
        }]
        booking, _ = create_booking(payload)
        invoice = booking.invoices.get(invoice_type=Invoice.Type.ROOM_BOOKING)
        payment = record_payment(booking, {
            "invoice_id": invoice.id,
            "payment_type": Payment.Type.DEPOSIT,
            "provider": Payment.Provider.CASH,
            "amount": Decimal("1000"),
            "status": Payment.Status.PAID,
        }, auto_assign=False)
        stale_snapshot = dict(payment.receipt_snapshot)
        stale_snapshot["invoice"] = dict(stale_snapshot["invoice"])
        stale_snapshot["invoice"]["tax_charges"] = [
            {**item, "amount": "1.00"}
            for item in stale_snapshot["invoice"]["tax_charges"]
        ]
        stale_snapshot["invoice"]["service_charges"] = [
            {**item, "amount": "1.00"}
            for item in stale_snapshot["invoice"]["service_charges"]
        ]
        payment.receipt_snapshot = stale_snapshot
        payment.save(update_fields=["receipt_snapshot"])

        response = self.client.patch(
            f"/api/v1/admin/bookings/{booking.id}/check-in-form/",
            {"rooms": [{
                "core_room_type_id": self.room_type.core_room_type_id,
                "rate_plan_id": self.rate_plan.id,
                "meal_plan_id": new_plan.id,
                "quantity": 2,
                "adults": 4,
                "children": 0,
                "extra_beds": 0,
            }]},
            format="json",
            HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
            HTTP_X_BOOKING_BUSINESS_ID=str(self.hotel.core_business_id),
        )

        self.assertEqual(response.status_code, 200, response.data)
        invoice.refresh_from_db()
        self.assertEqual(
            Decimal(invoice.charge_snapshot["taxes"][0]["amount"]),
            invoice.tax_total,
        )
        service_line = invoice.lines.get(metadata__line_type="invoice_service_charge")
        self.assertEqual(
            Decimal(invoice.charge_snapshot["service_charges"][0]["amount"]),
            service_line.total,
        )
        serialized = InvoiceSerializer(invoice).data
        self.assertEqual(
            serialized["pending_charge_groups"]["taxes"]["total"],
            Decimal("400.00"),
        )
        self.assertEqual(
            serialized["pending_charge_groups"]["service_charges"]["total"],
            Decimal("400.00"),
        )

    def test_check_in_form_keeps_paid_ota_invoice_locked_and_creates_pms_invoice(self):
        booking, _ = create_booking(self.payload())
        ota_invoice = booking.invoices.get(invoice_type=Invoice.Type.ROOM_BOOKING)
        record_payment(booking, {
            "invoice_id": ota_invoice.id,
            "payment_type": Payment.Type.FULL_PAYMENT,
            "provider": Payment.Provider.CASH,
            "amount": ota_invoice.total,
            "status": Payment.Status.PAID,
        }, auto_assign=False)
        ota_invoice.refresh_from_db()
        original_total = ota_invoice.total
        headers = {
            "HTTP_X_BOOKING_ADMIN_KEY": "test-admin-key",
            "HTTP_X_BOOKING_BUSINESS_ID": str(self.hotel.core_business_id),
        }

        response = self.client.patch(
            f"/api/v1/admin/bookings/{booking.id}/check-in-form/",
            {
                "invoice_adjustments[charges][0][description]": "Laundry",
                "invoice_adjustments[charges][0][amount]": "10000",
            },
            format="multipart",
            **headers,
        )

        self.assertEqual(response.status_code, 200, response.data)
        ota_invoice.refresh_from_db()
        self.assertEqual(ota_invoice.status, Invoice.Status.PAID)
        self.assertEqual(ota_invoice.total, original_total)
        pms_invoice = booking.invoices.get(charge_scope=Invoice.ChargeScope.PMS)
        self.assertEqual(response.data["data"]["invoice"]["id"], str(pms_invoice.id))
        self.assertEqual(pms_invoice.status, Invoice.Status.OPEN)
        self.assertEqual(pms_invoice.total, Decimal("10000"))

        repeated_update = self.client.patch(
            f"/api/v1/admin/bookings/{booking.id}/check-in-form/",
            {"contact_name": "Updated Guest"},
            format="multipart",
            **headers,
        )
        self.assertEqual(repeated_update.status_code, 200, repeated_update.data)
        pms_invoice.refresh_from_db()
        self.assertEqual(pms_invoice.status, Invoice.Status.OPEN)
        self.assertEqual(pms_invoice.total, Decimal("10000"))
        self.assertEqual(
            booking.invoices.filter(charge_scope=Invoice.ChargeScope.PMS).count(),
            1,
        )
        self.assertFalse(
            booking.invoices.filter(status=Invoice.Status.VOID).exists(),
        )

    def test_check_in_form_accepts_unchanged_current_room_even_if_marked_occupied(self):
        room = PhysicalRoom.objects.create(hotel=self.hotel, room_type=self.room_type, room_number="303-S")
        booking = create_admin_reservation({
            **self.payload(),
            "source": Booking.Source.PMS,
            "rooms": [{
                "core_room_type_id": self.room_type.core_room_type_id,
                "rate_plan_id": self.rate_plan.id,
                "quantity": 1,
                "adults": 1,
                "children": 0,
                "physical_room_ids": [room.id],
            }],
        })
        room.status = PhysicalRoom.Status.OCCUPIED
        room.save(update_fields=["status"])
        headers = {
            "HTTP_X_BOOKING_ADMIN_KEY": "test-admin-key",
            "HTTP_X_BOOKING_BUSINESS_ID": str(self.hotel.core_business_id),
        }

        response = self.client.patch(
            f"/api/v1/admin/bookings/{booking.id}/check-in-form/",
            {
                "physical_room_id": str(room.id),
                "rate_plan_id": str(self.rate_plan.id),
                "check_in": str(booking.check_in),
                "check_out": str(booking.check_out),
                "adults": "1",
                "children": "0",
                "extra_beds": "0",
                "contact_name": booking.contact_name,
                "contact_phone": booking.contact_phone,
                "guest[0][name]": "Updated Existing Guest",
                "guest[0][nrc_number]": "8/MAMANA(N)123465",
                "guest[0][is_primary]": "true",
            },
            format="multipart",
            **headers,
        )

        self.assertEqual(response.status_code, 200, response.data)
        booking.refresh_from_db()
        room.refresh_from_db()
        self.assertEqual(booking.rooms.get().assignments.get().physical_room, room)
        self.assertEqual(room.status, PhysicalRoom.Status.VACANT)
        self.assertEqual(booking.guests.count(), 1)
        guest = booking.guests.get()
        self.assertEqual(guest.name, "Updated Existing Guest")
        self.assertEqual(guest.nrc_number, "8/MAMANA(N)123465")

        checked_in = self.client.post(
            f"/api/v1/admin/bookings/{booking.id}/check-in/",
            {"verification_confirmed": True},
            format="json",
            **headers,
        )
        self.assertEqual(checked_in.status_code, 200, checked_in.data)
        booking.refresh_from_db()
        room.refresh_from_db()
        self.assertEqual(booking.status, Booking.Status.CHECKED_IN)
        self.assertEqual(room.status, PhysicalRoom.Status.OCCUPIED)

    def test_check_in_form_reports_actual_checked_in_booking_conflict(self):
        room = PhysicalRoom.objects.create(hotel=self.hotel, room_type=self.room_type, room_number="303-C")
        PhysicalRoom.objects.create(hotel=self.hotel, room_type=self.room_type, room_number="303-C2")
        PhysicalRoom.objects.create(hotel=self.hotel, room_type=self.room_type, room_number="303-C3")
        occupied_booking = create_walk_in_booking(
            {
                "physical_room_id": room.id,
                "rate_plan_id": self.rate_plan.id,
                "check_in": self.check_in,
                "check_out": self.check_out,
                "contact_name": "Existing Stay",
                "contact_phone": "091111111",
                "guest_market": "local",
                "adults": 1,
                "children": 0,
                "guests": [{"name": "Existing Stay", "identity_number": "NRC-OLD", "is_primary": True}],
            },
            core_business_id=self.hotel.core_business_id,
            check_in_immediately=True,
        )
        reserved_booking, _ = create_booking(self.payload())
        record_payment(reserved_booking, {
            "payment_type": Payment.Type.FULL_PAYMENT,
            "provider": Payment.Provider.CASH,
            "amount": reserved_booking.grand_total,
            "status": Payment.Status.PAID,
        }, auto_assign=False)
        reserved_booking.refresh_from_db()
        RoomAssignment.objects.create(
            booking_room=reserved_booking.rooms.get(), physical_room=room,
        )
        headers = {
            "HTTP_X_BOOKING_ADMIN_KEY": "test-admin-key",
            "HTTP_X_BOOKING_BUSINESS_ID": str(self.hotel.core_business_id),
        }

        response = self.client.patch(
            f"/api/v1/admin/bookings/{reserved_booking.id}/check-in-form/",
            {"physical_room_id": room.id},
            format="json",
            **headers,
        )

        self.assertEqual(response.status_code, 400, response.data)
        conflict = response.data["data"]["conflict_bookings"][0]
        self.assertEqual(conflict["booking_id"], str(occupied_booking.id))
        self.assertEqual(conflict["reference"], occupied_booking.reference)
        self.assertEqual(conflict["status"], "occupied")

        board = self.client.get(
            "/api/v1/admin/room-board/", {"date": str(self.check_in)}, **headers,
        )
        board_room = next(item for item in board.data["data"]["rooms"] if item["id"] == room.id)
        self.assertEqual(board_room["display_status"], "occupied")
        self.assertEqual(str(board_room["current_booking"]["id"]), str(occupied_booking.id))
        self.assertEqual(
            [item["booking_reference"] for item in board_room["next_reservations"]],
            [reserved_booking.reference],
        )

    def test_check_in_form_allows_currently_occupied_room_for_non_overlapping_future_stay(self):
        room = PhysicalRoom.objects.create(
            hotel=self.hotel, room_type=self.room_type, room_number="303-FUTURE",
        )
        occupied_booking = create_walk_in_booking(
            {
                "physical_room_id": room.id,
                "rate_plan_id": self.rate_plan.id,
                "check_in": self.check_in,
                "check_out": self.check_out,
                "contact_name": "Current Guest",
                "contact_phone": "091111111",
                "guest_market": "local",
                "adults": 1,
                "children": 0,
                "guests": [{"name": "Current Guest", "is_primary": True}],
            },
            core_business_id=self.hotel.core_business_id,
            check_in_immediately=True,
        )
        future_payload = self.payload()
        future_payload["check_in"] = occupied_booking.check_out + timedelta(days=2)
        future_payload["check_out"] = future_payload["check_in"] + timedelta(days=1)
        future_payload["rooms"][0]["quantity"] = 1
        future_payload["rooms"][0]["adults"] = 1
        future_payload["rooms"][0]["extra_beds"] = 0
        ensure_daily_inventory_for_room_type(self.room_type)
        future_booking, _ = create_booking(future_payload)
        RoomAssignment.objects.create(
            booking_room=future_booking.rooms.get(), physical_room=room,
        )

        response = self.client.patch(
            f"/api/v1/admin/bookings/{future_booking.id}/check-in-form/",
            {
                "adults": 1,
                "children": 0,
                "rooms": [{
                    "core_room_type_id": self.room_type.core_room_type_id,
                    "rate_plan_id": self.rate_plan.id,
                    "quantity": 1,
                    "extra_beds": 0,
                    "physical_room_ids": [room.id],
                }],
            },
            format="json",
            HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
            HTTP_X_BOOKING_BUSINESS_ID=str(self.hotel.core_business_id),
        )

        self.assertEqual(response.status_code, 200, response.data)
        room.refresh_from_db()
        self.assertEqual(room.status, PhysicalRoom.Status.OCCUPIED)
        self.assertEqual(
            future_booking.rooms.get().assignments.get().physical_room_id,
            room.id,
        )

    def test_check_in_form_rejects_date_update_overlapping_assigned_room(self):
        room = PhysicalRoom.objects.create(hotel=self.hotel, room_type=self.room_type, room_number="303-O")
        first = create_admin_reservation({
            **self.payload(),
            "source": Booking.Source.PMS,
            "rooms": [{
                "core_room_type_id": self.room_type.core_room_type_id,
                "rate_plan_id": self.rate_plan.id,
                "quantity": 1,
                "adults": 1,
                "children": 0,
                "physical_room_ids": [room.id],
            }],
        })
        later_payload = self.payload()
        later_payload["check_in"] = self.check_out
        later_payload["check_out"] = self.check_out + timedelta(days=2)
        later_payload["source"] = Booking.Source.PMS
        later_payload["rooms"] = [{
            "core_room_type_id": self.room_type.core_room_type_id,
            "rate_plan_id": self.rate_plan.id,
            "quantity": 1,
            "adults": 1,
            "children": 0,
            "physical_room_ids": [room.id],
        }]
        create_admin_reservation(later_payload)
        headers = {
            "HTTP_X_BOOKING_ADMIN_KEY": "test-admin-key",
            "HTTP_X_BOOKING_BUSINESS_ID": str(self.hotel.core_business_id),
        }

        response = self.client.patch(
            f"/api/v1/admin/bookings/{first.id}/check-in-form/",
            {"check_out": str(self.check_out + timedelta(days=1))},
            format="json",
            **headers,
        )

        self.assertEqual(response.status_code, 400, response.data)
        first.refresh_from_db()
        self.assertEqual(first.check_out, self.check_out)

    def test_legacy_walk_in_api_checks_in_immediately_without_identity_verification(self):
        room = PhysicalRoom.objects.create(hotel=self.hotel, room_type=self.room_type, room_number="304")
        response = self.client.post(
            "/api/v1/admin/walk-in-bookings/",
            {
                "physical_room_id": room.id,
                "rate_plan_id": self.rate_plan.id,
                "check_in": str(self.check_in),
                "check_out": str(self.check_out),
                "contact_name": "Legacy Walk In",
                "contact_phone": "091111111",
                "guest_market": "local",
                "adults": 1,
                "children": 0,
                "guests": [{"name": "Legacy Walk In", "is_primary": True}],
                "payment": {"provider": "cash", "status": "paid"},
            },
            format="json",
            HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
            HTTP_X_BOOKING_BUSINESS_ID=str(self.hotel.core_business_id),
        )
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["data"]["status"], Booking.Status.CHECKED_IN)
        booking = Booking.objects.get(id=response.data["data"]["id"])
        room.refresh_from_db()
        self.assertEqual(booking.status, Booking.Status.CHECKED_IN)
        self.assertEqual(room.status, PhysicalRoom.Status.OCCUPIED)
        self.assertFalse(booking.guests.filter(identity_documents__isnull=False).exists())

    def test_checkout_releases_daily_inventory_for_room_to_be_resold(self):
        room = PhysicalRoom.objects.create(hotel=self.hotel, room_type=self.room_type, room_number="304-R")
        booking = create_walk_in_booking(
            {
                "physical_room_id": room.id,
                "rate_plan_id": self.rate_plan.id,
                "check_in": self.check_in,
                "check_out": self.check_out,
                "contact_name": "First Guest",
                "contact_phone": "091111111",
                "guest_market": "local",
                "adults": 1,
                "children": 0,
                "guests": [{"name": "First Guest", "is_primary": True}],
            },
            core_business_id=self.hotel.core_business_id,
            check_in_immediately=True,
        )
        self.assertEqual(
            list(DailyInventory.objects.order_by("stay_date").values_list("reserved_rooms", flat=True)),
            [1, 1],
        )
        headers = {
            "HTTP_X_BOOKING_ADMIN_KEY": "test-admin-key",
            "HTTP_X_BOOKING_BUSINESS_ID": str(self.hotel.core_business_id),
        }
        checked_out = self.client.post(
            f"/api/v1/admin/bookings/{booking.id}/check-out/", {}, format="json", **headers,
        )
        self.assertEqual(checked_out.status_code, 200, checked_out.data)
        room.refresh_from_db()
        self.assertEqual(room.status, PhysicalRoom.Status.CLEANING)
        self.assertEqual(
            list(DailyInventory.objects.order_by("stay_date").values_list("reserved_rooms", flat=True)),
            [0, 0],
        )
        room.status = PhysicalRoom.Status.VACANT
        room.save(update_fields=["status"])
        DailyInventory.objects.update(reserved_rooms=1)
        second_booking = self.client.post(
            "/api/v1/admin/walk-in-booking-v2/",
            {
                "workflow": "direct_check_in",
                "physical_room_id": room.id,
                "rate_plan_id": self.rate_plan.id,
                "check_in": str(self.check_in),
                "check_out": str(self.check_out),
                "contact_name": "Second Guest",
                "contact_phone": "092222222",
                "guest_market": "local",
                "adults": 1,
                "children": 0,
                "guests": [{"name": "Second Guest", "is_primary": True}],
            },
            format="json",
            **headers,
        )
        self.assertEqual(second_booking.status_code, 201, second_booking.data)
        self.assertEqual(
            list(DailyInventory.objects.order_by("stay_date").values_list("reserved_rooms", flat=True)),
            [1, 1],
        )

    def test_checked_in_booking_can_check_out_one_room_at_a_time(self):
        rooms = [
            PhysicalRoom.objects.create(
                hotel=self.hotel,
                room_type=self.room_type,
                room_number=f"SINGLE-{number}",
                status=PhysicalRoom.Status.OCCUPIED,
            )
            for number in range(1, 4)
        ]
        booking = Booking.objects.create(
            reference="SINGLE-CHECKOUT",
            hotel=self.hotel,
            status=Booking.Status.CHECKED_IN,
            source=Booking.Source.OTA,
            check_in=self.check_in,
            check_out=self.check_out,
            contact_name="Three Room Guest",
            contact_phone="091111111",
        )
        booking_room = BookingRoom.objects.create(
            booking=booking,
            room_type=self.room_type,
            rate_plan=self.rate_plan,
            quantity=3,
            adults=3,
        )
        assignments = [
            RoomAssignment.objects.create(booking_room=booking_room, physical_room=room)
            for room in rooms
        ]
        for stay_date in [self.check_in, self.check_in + timedelta(days=1)]:
            DailyInventory.objects.update_or_create(
                room_type=self.room_type,
                stay_date=stay_date,
                defaults={"total_rooms": 3, "reserved_rooms": 3},
            )
        headers = {
            "HTTP_X_BOOKING_ADMIN_KEY": "test-admin-key",
            "HTTP_X_BOOKING_BUSINESS_ID": str(self.hotel.core_business_id),
        }

        for index, assignment in enumerate(assignments, start=1):
            response = self.client.post(
                f"/api/v1/admin/bookings/{booking.id}/check-out-room/",
                {"assignment_id": assignment.id},
                format="json",
                **headers,
            )
            self.assertEqual(response.status_code, 200, response.data)
            booking.refresh_from_db()
            rooms[index - 1].refresh_from_db()
            assignment.refresh_from_db()
            self.assertEqual(rooms[index - 1].status, PhysicalRoom.Status.CLEANING)
            self.assertIsNotNone(assignment.released_at)
            self.assertEqual(response.data["data"]["remaining_checked_in_rooms"], 3 - index)
            self.assertEqual(
                list(DailyInventory.objects.order_by("stay_date").values_list("reserved_rooms", flat=True)),
                [3 - index, 3 - index],
            )
            expected_status = (
                Booking.Status.CHECKED_OUT if index == 3 else Booking.Status.CHECKED_IN
            )
            self.assertEqual(booking.status, expected_status)

        self.assertEqual(
            PhysicalRoomActionHistory.objects.filter(
                booking=booking,
                action=PhysicalRoomActionHistory.Action.CHECKED_OUT,
            ).count(),
            3,
        )

    def setUp(self):
        super().setUp()
        self.client = APIClient()

    def core_access_token(self, *, is_superuser=True, user_id=9001):
        now = timezone.now()
        return TokenBackend(algorithm="HS256", signing_key="test-core-jwt-key").encode({
            "token_type": "access",
            "user_id": user_id,
            "email": "admin@visit77.com",
            "is_staff": True,
            "is_superuser": is_superuser,
            "iat": int(now.timestamp()),
            "exp": int((now + timedelta(minutes=10)).timestamp()),
        })

    def test_public_availability(self):
        cancellation_policy = {"type": "refund_rules", "rules": [{"hours": 24, "refund_percentage": 50}]}
        self.hotel.core_snapshot = {"hotel_cancellation_policy": cancellation_policy}
        self.hotel.save(update_fields=["core_snapshot"])
        for number in range(1, 4):
            PhysicalRoom.objects.create(
                hotel=self.hotel,
                room_type=self.room_type,
                room_number=f"OTA-{number}",
                ota_enabled=True,
                ota_sale_open=True,
            )
        self.room_type.core_snapshot = {
            "amenities": [{"id": 1, "name": "Wi-Fi"}],
            "facilities": [{"id": 2, "name": "Air Conditioning"}],
            "photos": [{"id": 3, "image": "https://media.example.com/double-room.jpg"}],
            "room_standard": {"id": 4, "name": "Deluxe"},
            "bed_type": {"id": 5, "name": "King Bed"},
            "room_area": 320,
            "area_unit": "sqft",
            "local_base_price": "80000.00",
            "local_base_currency": "MMK",
            "local_usd_display_price": "20.00",
            "foreign_base_price": "100000.00",
            "foreign_base_currency": "MMK",
            "foreign_usd_display_price": "25.00",
            "extra_bed_available": True,
            "extra_bed_quantity": 1,
        }
        self.room_type.save(update_fields=["core_snapshot"])
        self.rate_plan.is_default = True
        self.rate_plan.usd_display_price = Decimal("20")
        self.room_type.extra_bed_local_mmk_price = Decimal("30000")
        self.room_type.extra_bed_local_usd_price = Decimal("8")
        self.room_type.save(update_fields=["extra_bed_local_mmk_price", "extra_bed_local_usd_price"])
        self.rate_plan.save(update_fields=[
            "is_default", "usd_display_price",
        ])
        response = self.client.get(
            f"/api/v1/public/hotels/{self.hotel.core_business_id}/availability/",
            {"check_in": self.check_in, "check_out": self.check_out, "adults": 2, "guest_market": "local"},
        )
        self.assertEqual(response.status_code, 200)
        room_type = response.data["data"]["room_types"][0]
        self.assertEqual(room_type["available_rooms"], 3)
        self.assertEqual(room_type["amenities"], [{"id": 1, "name": "Wi-Fi"}])
        self.assertEqual(room_type["photos"][0]["id"], 3)
        self.assertEqual(room_type["room_standard"], {"id": 4, "name": "Deluxe"})
        self.assertEqual(room_type["default_price"]["base_price"], Decimal("80000"))
        self.assertEqual(room_type["default_price"]["base_currency"], "MMK")
        self.assertEqual(room_type["default_rate_plan"]["id"], self.rate_plan.id)
        self.assertTrue(room_type["rate_plans"][0]["is_default"])
        self.assertEqual(room_type["extra_bed_price"]["base_price"], Decimal("30000"))
        self.assertEqual(room_type["extra_bed_price"]["base_currency"], "MMK")
        self.assertEqual(room_type["extra_bed_price"]["usd_display_price"], Decimal("8"))
        self.assertEqual(room_type["extra_bed_price"]["pricing_unit"], "per_bed_per_night")
        self.assertEqual(room_type["extra_bed_base_price"], Decimal("30000"))
        self.assertEqual(room_type["rate_plans"][0]["extra_bed_base_price"], Decimal("30000"))
        self.assertTrue(room_type["extra_bed_available"])
        self.assertEqual(room_type["extra_bed_count"], 1)
        self.assertEqual(room_type["hotel_cancellation_policy"], cancellation_policy)
        self.assertEqual(room_type["cancellation_policy"], cancellation_policy)

    def test_public_ota_room_type_catalog_only_returns_ota_selected_room_types_without_availability(self):
        cancellation_policy = {"type": "free_full_refund"}
        self.hotel.core_snapshot = {"hotel_cancellation_policy": cancellation_policy}
        self.hotel.save(update_fields=["core_snapshot"])
        self.room_type.core_snapshot = {
            "photos": [{"id": 3, "image": "https://media.example.com/double-room.jpg"}],
            "amenities": [{"id": 1, "name": "Wi-Fi"}],
            "room_view": [{"id": 4, "name": "City View"}],
            "beds": [{"id": 5, "name": "King Bed", "quantity": 1}],
        }
        self.room_type.save(update_fields=["core_snapshot"])
        self.rate_plan.is_default = True
        self.rate_plan.save(update_fields=["is_default"])
        PhysicalRoom.objects.create(
            hotel=self.hotel,
            room_type=self.room_type,
            room_number="OTA-CATALOG-1",
            ota_enabled=True,
        )
        PhysicalRoom.objects.create(
            hotel=self.hotel,
            room_type=self.room_type,
            room_number="OTA-CATALOG-2",
            ota_enabled=False,
        )
        hidden_room_type = RoomType.objects.create(
            hotel=self.hotel,
            core_room_type_id=9991,
            name="PMS-only Room Type",
        )
        RatePlan.objects.create(
            room_type=hidden_room_type,
            code="hidden-local",
            name="Hidden Local",
            guest_market=RatePlan.GuestMarket.LOCAL,
            default_price=Decimal("50000"),
        )
        PhysicalRoom.objects.create(
            hotel=self.hotel,
            room_type=hidden_room_type,
            room_number="PMS-ONLY-1",
            ota_enabled=False,
        )

        response = self.client.get(
            f"/api/v1/public/hotels/{self.hotel.core_business_id}/ota-room-types/",
            {"guest_market": "local", "display_currency": "MMK"},
        )

        self.assertEqual(response.status_code, 200, response.data)
        payload = response.data["data"]
        self.assertFalse(payload["availability_calculated"])
        self.assertEqual(len(payload["room_types"]), 1)
        room_type = payload["room_types"][0]
        self.assertEqual(room_type["core_room_type_id"], self.room_type.core_room_type_id)
        self.assertEqual(room_type["ota_enabled_room_count"], 1)
        self.assertFalse(room_type["availability_calculated"])
        self.assertNotIn("available_rooms", room_type)
        self.assertNotIn("room_list", room_type)
        self.assertEqual(room_type["amenities"][0]["name"], "Wi-Fi")
        self.assertEqual(room_type["default_price"]["rate_plan_id"], self.rate_plan.id)
        self.assertEqual(room_type["hotel_cancellation_policy"], cancellation_policy)
        self.assertEqual(room_type["cancellation_policy"], cancellation_policy)

    def test_public_ota_room_type_catalog_rejects_pms_only_hotel(self):
        self.hotel.package = Hotel.Package.PMS
        self.hotel.save(update_fields=["package"])

        response = self.client.get(
            f"/api/v1/public/hotels/{self.hotel.core_business_id}/ota-room-types/",
        )

        self.assertEqual(response.status_code, 404, response.data)

    def test_public_hotel_room_type_catalog_returns_ota_and_regular_room_types(self):
        self.hotel.package = Hotel.Package.OTA_PMS
        self.hotel.save(update_fields=["package"])
        PhysicalRoom.objects.create(
            hotel=self.hotel,
            room_type=self.room_type,
            room_number="PUBLIC-OTA-1",
            ota_enabled=True,
            ota_sale_open=True,
        )
        regular_room_type = RoomType.objects.create(
            hotel=self.hotel,
            core_room_type_id=9912,
            name="Regular Room Type",
        )
        RatePlan.objects.create(
            room_type=regular_room_type,
            code="regular-local",
            name="Regular Local",
            guest_market=RatePlan.GuestMarket.LOCAL,
            default_price=Decimal("50000"),
        )
        PhysicalRoom.objects.create(
            hotel=self.hotel,
            room_type=regular_room_type,
            room_number="PUBLIC-PMS-1",
            ota_enabled=False,
        )

        response = self.client.get(
            f"/api/v1/public/hotels/{self.hotel.core_business_id}/room-types/",
            {"guest_market": "local"},
        )

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(
            response.data["data"]["hotel"]["direct_booking_package"],
            Hotel.Package.OTA_PMS,
        )
        self.assertNotIn("package", response.data["data"]["hotel"])
        room_types = response.data["data"]["room_types"]
        self.assertEqual(len(room_types), 2)
        ota_room_type = next(item for item in room_types if item["room_type_id"] == self.room_type.id)
        regular = next(item for item in room_types if item["room_type_id"] == regular_room_type.id)
        self.assertTrue(ota_room_type["ota_enabled"])
        self.assertTrue(ota_room_type["ota_available"])
        self.assertEqual(ota_room_type["ota_enabled_room_count"], 1)
        self.assertFalse(regular["ota_enabled"])
        self.assertFalse(regular["ota_available"])
        self.assertEqual(regular["ota_enabled_room_count"], 0)

        query_response = self.client.get(
            "/api/v1/public/room-types/",
            {"business_id": self.hotel.core_business_id, "guest_market": "local"},
        )
        self.assertEqual(query_response.status_code, 200, query_response.data)
        self.assertEqual(len(query_response.data["data"]["room_types"]), 2)

    def test_public_room_type_catalog_does_not_require_package_or_trial(self):
        self.hotel.package = Hotel.Package.FREE
        self.hotel.access_snapshot = {
            "public_booking_enabled": False,
            "trial": {
                "is_active": False,
                "ends_at": (timezone.now() - timedelta(days=1)).isoformat(),
            },
        }
        self.hotel.save(update_fields=["package", "access_snapshot"])

        response = self.client.get(
            "/api/v1/public/room-types/",
            {"business_id": self.hotel.core_business_id},
        )

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(
            response.data["data"]["hotel"]["direct_booking_package"],
            Hotel.Package.FREE,
        )
        self.assertEqual(len(response.data["data"]["room_types"]), 1)
        self.assertEqual(
            response.data["data"]["room_types"][0]["room_type_id"],
            self.room_type.id,
        )

    def test_public_meal_plans_are_hotel_level_and_do_not_require_room_links(self):
        standalone_plan = MealPlan.objects.create(
            hotel=self.hotel,
            core_meal_plan_id=99001,
            name="Guest Choice Package",
            plan_type=MealPlan.PlanType.PACKAGE,
            local_base_price=Decimal("25000"),
            foreign_base_price=Decimal("35000"),
        )
        self.assertFalse(RoomTypeMealPlan.objects.filter(meal_plan=standalone_plan).exists())

        plans_response = self.client.get(
            f"/api/v1/public/hotels/{self.hotel.core_business_id}/meal-plans/",
        )
        catalog_response = self.client.get(
            f"/api/v1/public/hotels/{self.hotel.core_business_id}/room-types/",
            {"guest_market": "local"},
        )

        self.assertEqual(plans_response.status_code, 200, plans_response.data)
        self.assertEqual(catalog_response.status_code, 200, catalog_response.data)
        self.assertIn(
            standalone_plan.id,
            [item["id"] for item in plans_response.data["data"]["meal_plans"]],
        )
        self.assertIn(
            standalone_plan.id,
            [item["id"] for item in catalog_response.data["data"]["meal_plans"]],
        )
        for room_type in catalog_response.data["data"]["room_types"]:
            self.assertIn(standalone_plan.id, [item["id"] for item in room_type["meal_plans"]])

        payload = self.payload()
        payload["rooms"][0]["meal_plan_ids"] = [standalone_plan.id]
        create_response = self.client.post("/api/v1/public/bookings/", payload, format="json")
        self.assertEqual(create_response.status_code, 201, create_response.data)
        booking_room = Booking.objects.get(id=create_response.data["data"]["id"]).rooms.get()
        self.assertEqual(booking_room.meal_plan_snapshots[0]["meal_plan_id"], standalone_plan.id)

    def test_ota_room_selection_controls_public_availability(self):
        self.hotel.package = Hotel.Package.OTA_PMS
        self.hotel.save(update_fields=["package"])
        self.room_type.core_snapshot = {
            **self.room_type.core_snapshot,
            "room_standard": {"id": 4, "name": "Double Room"},
        }
        self.room_type.save(update_fields=["core_snapshot"])
        rooms = [
            PhysicalRoom.objects.create(
                hotel=self.hotel,
                room_type=self.room_type,
                core_physical_room_id=700 + index,
                room_number=f"OTA-{index}",
                core_snapshot={
                    "beds": [{
                        "quantity": 1,
                        "bed_type": {"id": 2, "name": "King Bed"},
                    }],
                    "room_views": [{"id": 3, "name": "Garden View"}],
                    "room_area": 305,
                    "area_unit": "sqft",
                },
            )
            for index in range(1, 4)
        ]
        headers = {
            "HTTP_X_BOOKING_ADMIN_KEY": "test-admin-key",
            "HTTP_X_BOOKING_BUSINESS_ID": str(self.hotel.core_business_id),
        }

        updated = self.client.put(
            "/api/v1/admin/ota-rooms/selection/",
            {
                "selected_room_ids": [rooms[0].id],
                "deselected_room_ids": [rooms[1].id, rooms[2].id],
            },
            format="json",
            **headers,
        )
        self.assertEqual(updated.status_code, 200, updated.data)
        self.assertEqual(updated.data["data"]["total_rooms"], 3)
        self.assertEqual(updated.data["data"]["total_ota_rooms"], 1)
        self.assertEqual(updated.data["data"]["selected_room_ids"], [rooms[0].id])
        self.assertFalse(updated.data["data"]["include_unselected"])
        room_rows = updated.data["data"]["room_types"][0]["rooms"]
        self.assertEqual(
            [item["physical_room_id"] for item in room_rows],
            [rooms[0].id],
        )
        selected_room = next(item for item in room_rows if item["physical_room_id"] == rooms[0].id)
        self.assertTrue(selected_room["is_ota_selected"])
        self.assertEqual(selected_room["room_type_name"], "Double Room")
        self.assertEqual(selected_room["room_standard"]["name"], "Double Room")
        self.assertEqual(selected_room["bed_type"]["name"], "King Bed")
        self.assertEqual(selected_room["room_view"]["name"], "Garden View")
        self.assertEqual(selected_room["room_area"], 305)
        self.assertEqual(selected_room["area_unit"], "sqft")
        self.assertEqual(selected_room["size_sqft"], 305)
        self.assertEqual(selected_room["room_area_text"], "305 sqft")
        self.assertTrue(all(item["is_ota_selected"] for item in room_rows))

        selected_only = self.client.get(
            "/api/v1/admin/ota-rooms/selection/?timeline_status=all",
            **headers,
        )
        self.assertEqual(selected_only.status_code, 200, selected_only.data)
        self.assertFalse(selected_only.data["data"]["include_unselected"])
        self.assertEqual(selected_only.data["data"]["total_rooms"], 3)
        self.assertEqual(selected_only.data["data"]["total_ota_rooms"], 1)
        self.assertEqual(
            [room["physical_room_id"] for group in selected_only.data["data"]["room_types"] for room in group["rooms"]],
            [rooms[0].id],
        )

        all_rooms = self.client.get(
            "/api/v1/admin/ota-rooms/selection/?timeline_status=all&include_unselected=true",
            **headers,
        )
        self.assertTrue(all_rooms.data["data"]["include_unselected"])
        self.assertEqual(
            len([room for group in all_rooms.data["data"]["room_types"] for room in group["rooms"]]),
            3,
        )

        availability = self.client.get(
            f"/api/v1/public/hotels/{self.hotel.core_business_id}/availability/",
            {"check_in": self.check_in, "check_out": self.check_out, "adults": 2, "guest_market": "local"},
        )
        self.assertEqual(availability.status_code, 200, availability.data)
        self.assertEqual(availability.data["data"]["room_types"][0]["available_rooms"], 1)

        history = self.client.get(
            f"/api/v1/admin/physical-rooms/{rooms[1].core_physical_room_id}/history/",
            {"include_system_events": "true"},
            **headers,
        )
        self.assertEqual(history.status_code, 200, history.data)
        self.assertTrue(history.data["data"][0]["metadata"]["ota_selection_changed"])
        self.assertFalse(history.data["data"][0]["metadata"]["ota_enabled"])

        deselected_all = self.client.put(
            "/api/v1/admin/ota-rooms/selection/",
            {
                "selected_room_ids": [],
                "deselected_room_ids": [room.id for room in rooms],
            },
            format="json",
            **headers,
        )
        self.assertEqual(deselected_all.status_code, 200, deselected_all.data)
        self.assertEqual(deselected_all.data["data"]["total_rooms"], 3)
        self.assertEqual(deselected_all.data["data"]["total_ota_rooms"], 0)
        self.assertEqual(len(deselected_all.data["data"]["room_types"]), 1)
        room_type_row = deselected_all.data["data"]["room_types"][0]
        self.assertEqual(room_type_row["room_type_id"], self.room_type.id)
        self.assertEqual(room_type_row["total_rooms"], 3)
        self.assertEqual(room_type_row["selected_count"], 0)
        self.assertEqual(room_type_row["rooms"], [])

    def test_ota_record_list_is_flat_check_in_first_and_keeps_same_room_bookings(self):
        ota_room = PhysicalRoom.objects.create(
            hotel=self.hotel,
            room_type=self.room_type,
            core_physical_room_id=797,
            room_number="301",
            ota_enabled=True,
        )
        disabled_room = PhysicalRoom.objects.create(
            hotel=self.hotel,
            room_type=self.room_type,
            core_physical_room_id=798,
            room_number="302",
            ota_enabled=False,
        )

        def assign(reference, room, source, check_in):
            booking = Booking.objects.create(
                reference=reference,
                hotel=self.hotel,
                status=Booking.Status.CONFIRMED,
                source=source,
                check_in=check_in,
                check_out=check_in + timedelta(days=2),
                contact_name=f"{reference} Guest",
                contact_phone="091111111",
                grand_total=Decimal("80000"),
            )
            booking_room = BookingRoom.objects.create(
                booking=booking,
                room_type=self.room_type,
                rate_plan=self.rate_plan,
                adults=2,
                children=1,
                total=Decimal("80000"),
            )
            RoomAssignment.objects.create(booking_room=booking_room, physical_room=room)
            return booking

        older = assign("OTA-301-OLDER", ota_room, Booking.Source.OTA, self.check_in)
        newer = assign(
            "OTA-301-NEWER", ota_room, Booking.Source.OTA, self.check_in + timedelta(days=4),
        )
        Guest.objects.create(
            booking=newer,
            name="Primary Guest",
            phone="09111111111",
            email="primary@example.com",
            is_primary=True,
        )
        Guest.objects.create(
            booking=newer,
            name="Second Guest",
            phone="09222222222",
            email="second@example.com",
            is_primary=False,
        )
        assign("OTA-DISABLED", disabled_room, Booking.Source.OTA, self.check_in)
        Booking.objects.filter(id=older.id).update(created_at=timezone.now() - timedelta(hours=1))
        Booking.objects.filter(id=newer.id).update(created_at=timezone.now())
        payment = record_payment(newer, {
            "provider": Payment.Provider.CASH,
            "amount": newer.grand_total,
            "status": Payment.Status.PAID,
        })

        response = self.client.get(
            "/api/v1/admin/ota-records/",
            HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
            HTTP_X_BOOKING_BUSINESS_ID=str(self.hotel.core_business_id),
        )

        self.assertEqual(response.status_code, 200, response.data)
        data = response.data["data"]
        self.assertEqual(data["ordering"], "-check_in")
        self.assertEqual(data["count"], 3)
        self.assertEqual(
            [record["booking_reference"] for record in data["rooms"]],
            ["OTA-301-NEWER", "OTA-DISABLED", "OTA-301-OLDER"],
        )
        self.assertEqual(
            [record["room_number"] for record in data["rooms"]],
            ["301", "302", "301"],
        )
        newer.refresh_from_db()
        self.assertEqual(data["rooms"][0]["booking_code"], newer.booking_code)
        self.assertEqual(
            [guest["name"] for guest in data["rooms"][0]["guests"]],
            ["Primary Guest", "Second Guest"],
        )
        self.assertEqual(data["rooms"][0]["guests"][0]["email"], "primary@example.com")
        self.assertIn("invoice_url", data["rooms"][0])
        self.assertIn("receipt_url", data["rooms"][0])
        self.assertEqual(
            data["rooms"][0]["invoice_url"],
            f"/api/v1/public/bookings/{newer.public_token}/invoices/{payment.invoice_id}/pdf/",
        )
        self.assertTrue(data["rooms"][0]["invoices"][0]["invoice_pdf_url"].endswith(
            f"/api/v1/public/bookings/{newer.public_token}/invoices/{payment.invoice_id}/pdf/"
        ))
        self.assertEqual(
            data["rooms"][0]["receipt_url"],
            f"/api/v1/public/bookings/{newer.public_token}/receipts/{payment.id}/pdf/",
        )

    def test_ota_room_records_are_sorted_and_close_open_controls_sale(self):
        room = PhysicalRoom.objects.create(
            hotel=self.hotel,
            room_type=self.room_type,
            core_physical_room_id=799,
            room_number="OTA-TIMELINE",
            ota_enabled=True,
            ota_sale_open=True,
        )
        today = timezone.localdate()

        def assigned_booking(reference, check_in, check_out, status=Booking.Status.CONFIRMED):
            booking = Booking.objects.create(
                reference=reference,
                hotel=self.hotel,
                status=status,
                source=Booking.Source.OTA,
                check_in=check_in,
                check_out=check_out,
                contact_name=reference,
                contact_phone="091111111",
                grand_total=Decimal("80000"),
            )
            booking_room = BookingRoom.objects.create(
                booking=booking,
                room_type=self.room_type,
                rate_plan=self.rate_plan,
                adults=2,
                children=1,
                total=Decimal("80000"),
            )
            assignment = RoomAssignment.objects.create(booking_room=booking_room, physical_room=room)
            return booking, assignment

        current, current_assignment = assigned_booking(
            "OTA-CURRENT", today, today + timedelta(days=1), Booking.Status.CHECKED_IN,
        )
        upcoming_near, upcoming_near_assignment = assigned_booking(
            "OTA-UPCOMING-NEAR", today + timedelta(days=2), today + timedelta(days=3),
        )
        upcoming_far, upcoming_far_assignment = assigned_booking(
            "OTA-UPCOMING-FAR", today + timedelta(days=5), today + timedelta(days=7),
        )
        past_near, past_near_assignment = assigned_booking(
            "OTA-PAST-NEAR", today - timedelta(days=2), today - timedelta(days=1), Booking.Status.CHECKED_OUT,
        )
        past_far, past_far_assignment = assigned_booking(
            "OTA-PAST-FAR", today - timedelta(days=8), today - timedelta(days=6), Booking.Status.CHECKED_OUT,
        )
        current_payment = record_payment(current, {
            "provider": Payment.Provider.CASH,
            "amount": current.grand_total,
            "status": Payment.Status.PAID,
        })
        RoomAssignment.objects.filter(id__in=[past_near_assignment.id, past_far_assignment.id]).update(
            released_at=timezone.now(),
        )
        headers = {
            "HTTP_X_BOOKING_ADMIN_KEY": "test-admin-key",
            "HTTP_X_BOOKING_BUSINESS_ID": str(self.hotel.core_business_id),
        }

        response = self.client.get("/api/v1/admin/ota-rooms/selection/", **headers)

        self.assertEqual(response.status_code, 200, response.data)
        room_payload = response.data["data"]["room_types"][0]["rooms"][0]
        self.assertEqual(
            [item["booking_reference"] for item in room_payload["ota_records"]],
            ["OTA-CURRENT", "OTA-UPCOMING-NEAR", "OTA-UPCOMING-FAR", "OTA-PAST-NEAR", "OTA-PAST-FAR"],
        )
        self.assertEqual(
            [item["color"] for item in room_payload["ota_records"]],
            ["blue", "orange", "orange", "grey", "grey"],
        )
        self.assertEqual(room_payload["ota_record_summary"], {
            "all": 5,
            "active_today": 1,
            "upcoming": 2,
            "past": 2,
        })
        self.assertEqual(
            room_payload["ota_history_url"],
            f"/api/v1/admin/ota-rooms/{room.id}/history/",
        )

        history = self.client.get(
            f"/api/v1/admin/ota-rooms/{room.id}/history/",
            **headers,
        )
        self.assertEqual(history.status_code, 200, history.data)
        history_data = history.data["data"]
        self.assertEqual(history_data["physical_room"]["physical_room_id"], room.id)
        self.assertEqual(history_data["applied_timeline_status"], "all")
        self.assertEqual(history_data["ota_record_summary"], {
            "all": 5,
            "active_today": 1,
            "upcoming": 2,
            "past": 2,
        })
        self.assertEqual(
            [item["booking_reference"] for item in history_data["ota_records"]],
            ["OTA-CURRENT", "OTA-UPCOMING-NEAR", "OTA-UPCOMING-FAR", "OTA-PAST-NEAR", "OTA-PAST-FAR"],
        )
        current_record = room_payload["ota_records"][0]
        self.assertTrue(current_record["invoices"][0]["invoice_pdf_url"].endswith(
            f"/api/v1/public/bookings/{current.public_token}/invoices/{current_payment.invoice_id}/pdf/"
        ))
        self.assertEqual(
            current_record["invoice_url"],
            f"/api/v1/public/bookings/{current.public_token}/invoices/{current_payment.invoice_id}/pdf/",
        )
        self.assertEqual(
            current_record["receipt_url"],
            f"/api/v1/public/bookings/{current.public_token}/receipts/{current_payment.id}/pdf/",
        )

        for timeline_status, expected_references in [
            ("active_today", ["OTA-CURRENT"]),
            ("upcoming", ["OTA-UPCOMING-NEAR", "OTA-UPCOMING-FAR"]),
            ("past", ["OTA-PAST-NEAR", "OTA-PAST-FAR"]),
        ]:
            filtered = self.client.get(
                "/api/v1/admin/ota-rooms/selection/",
                {"timeline_status": timeline_status},
                **headers,
            )
            self.assertEqual(filtered.status_code, 200, filtered.data)
            filtered_room = filtered.data["data"]["room_types"][0]["rooms"][0]
            self.assertEqual(filtered.data["data"]["applied_timeline_status"], timeline_status)
            self.assertEqual(filtered_room["applied_timeline_status"], timeline_status)
            self.assertEqual(
                [item["booking_reference"] for item in filtered_room["ota_records"]],
                expected_references,
            )
            self.assertEqual(filtered_room["ota_record_count"], len(expected_references))
            self.assertEqual(filtered_room["ota_record_total"], 5)
            self.assertIsInstance(filtered_room["ota_record_count"], int)
            self.assertIsInstance(filtered_room["ota_record_total"], int)

            filtered_history = self.client.get(
                f"/api/v1/admin/ota-rooms/{room.id}/history/",
                {"timeline_status": timeline_status},
                **headers,
            )
            self.assertEqual(filtered_history.status_code, 200, filtered_history.data)
            self.assertEqual(
                [item["booking_reference"] for item in filtered_history.data["data"]["ota_records"]],
                expected_references,
            )
            self.assertEqual(filtered_history.data["data"]["ota_record_total"], 5)
            self.assertIsInstance(filtered_history.data["data"]["ota_record_total"], int)

        close_conflict = self.client.post(
            f"/api/v1/admin/ota-rooms/{room.id}/sale-status/",
            {"action": "close", "note": "Manual stop sale"},
            format="json",
            **headers,
        )
        self.assertEqual(close_conflict.status_code, 400, close_conflict.data)
        self.assertEqual(len(close_conflict.data["data"]["conflict_bookings"]), 3)

        Booking.objects.filter(id__in=[current.id, upcoming_near.id, upcoming_far.id]).update(
            status=Booking.Status.CANCELED,
        )
        RoomAssignment.objects.filter(id__in=[
            current_assignment.id, upcoming_near_assignment.id, upcoming_far_assignment.id,
        ]).update(released_at=timezone.now())
        closed = self.client.post(
            f"/api/v1/admin/ota-rooms/{room.id}/sale-status/",
            {"action": "close", "note": "Manual stop sale"},
            format="json",
            **headers,
        )
        self.assertEqual(closed.status_code, 200, closed.data)
        room.refresh_from_db()
        self.assertFalse(room.ota_sale_open)

        opened = self.client.post(
            f"/api/v1/admin/ota-rooms/{room.id}/sale-status/",
            {"action": "open"},
            format="json",
            **headers,
        )
        self.assertEqual(opened.status_code, 200, opened.data)
        room.refresh_from_db()
        self.assertTrue(room.ota_sale_open)

    def test_admin_room_type_api_includes_physical_room_ota_selection_state(self):
        self.room_type.core_snapshot = {
            "room_standard": {"id": 11, "name": "Double Room"},
            "bed_type": {"id": 12, "name": "King Bed"},
            "room_view": {"id": 13, "name": "Garden View"},
            "room_area": 305,
            "area_unit": "sqft",
        }
        self.room_type.save(update_fields=["core_snapshot"])
        selected = PhysicalRoom.objects.create(
            hotel=self.hotel,
            room_type=self.room_type,
            core_physical_room_id=781,
            room_number="OTA-SELECTED",
            ota_enabled=True,
        )
        deselected = PhysicalRoom.objects.create(
            hotel=self.hotel,
            room_type=self.room_type,
            core_physical_room_id=782,
            room_number="OTA-DESELECTED",
            ota_enabled=False,
        )
        response = self.client.get(
            "/api/v1/admin/room-types/",
            HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
            HTTP_X_BOOKING_BUSINESS_ID=str(self.hotel.core_business_id),
        )
        self.assertEqual(response.status_code, 200, response.data)
        room_type = next(item for item in response.data["data"] if item["id"] == self.room_type.id)
        self.assertEqual(room_type["total_room_count"], 2)
        self.assertEqual(room_type["ota_enabled_room_count"], 1)
        self.assertEqual(len(room_type["room_list"]), 2)
        selected_data = next(
            item for item in room_type["room_list"] if item["physical_room_id"] == selected.id
        )
        deselected_data = next(
            item for item in room_type["room_list"] if item["physical_room_id"] == deselected.id
        )
        self.assertTrue(selected_data["ota_enabled"])
        self.assertTrue(selected_data["is_ota_selected"])
        self.assertEqual(selected_data["ota_sale_status"], "open")
        self.assertEqual(selected_data["room_standard"]["name"], "Double Room")
        self.assertEqual(selected_data["bed_type"]["name"], "King Bed")
        self.assertEqual(selected_data["room_view"]["name"], "Garden View")
        self.assertEqual(selected_data["room_area"], 305)
        self.assertEqual(selected_data["area_unit"], "sqft")
        self.assertEqual(selected_data["size_sqft"], 305)
        self.assertEqual(selected_data["room_area_text"], "305 sqft")
        self.assertFalse(deselected_data["ota_enabled"])
        self.assertEqual(deselected_data["ota_sale_status"], "not_selected")
        self.assertEqual(
            [item["physical_room_id"] for item in room_type["room_list"]],
            [selected.id, deselected.id],
        )

        ota_only = self.client.get(
            "/api/v1/admin/room-types/",
            {"ota_enabled": "true"},
            HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
            HTTP_X_BOOKING_BUSINESS_ID=str(self.hotel.core_business_id),
        )
        self.assertEqual(ota_only.status_code, 200, ota_only.data)
        ota_room_type = next(item for item in ota_only.data["data"] if item["id"] == self.room_type.id)
        self.assertEqual(
            [item["physical_room_id"] for item in ota_room_type["room_list"]],
            [selected.id],
        )

        ota_only_alias = self.client.get(
            "/api/v1/admin/room-types/",
            {"ota_only": "true"},
            HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
            HTTP_X_BOOKING_BUSINESS_ID=str(self.hotel.core_business_id),
        )
        alias_room_type = next(
            item for item in ota_only_alias.data["data"] if item["id"] == self.room_type.id
        )
        self.assertEqual(
            [item["physical_room_id"] for item in alias_room_type["room_list"]],
            [selected.id],
        )

        disabled_only = self.client.get(
            "/api/v1/admin/room-types/",
            {"ota_enabled": "false"},
            HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
            HTTP_X_BOOKING_BUSINESS_ID=str(self.hotel.core_business_id),
        )
        self.assertEqual(disabled_only.status_code, 200, disabled_only.data)
        disabled_room_type = next(item for item in disabled_only.data["data"] if item["id"] == self.room_type.id)
        self.assertEqual(
            [item["physical_room_id"] for item in disabled_room_type["room_list"]],
            [deselected.id],
        )

        disabled_first = self.client.get(
            "/api/v1/admin/room-types/",
            {"ota_sort": "disabled_first"},
            HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
            HTTP_X_BOOKING_BUSINESS_ID=str(self.hotel.core_business_id),
        )
        self.assertEqual(disabled_first.status_code, 200, disabled_first.data)
        sorted_room_type = next(
            item for item in disabled_first.data["data"] if item["id"] == self.room_type.id
        )
        self.assertEqual(
            [item["physical_room_id"] for item in sorted_room_type["room_list"]],
            [deselected.id, selected.id],
        )

    def test_admin_room_type_api_hides_core_deleted_rows_by_default(self):
        self.room_type.core_active = False
        self.room_type.booking_enabled = False
        self.room_type.save(update_fields=["core_active", "booking_enabled"])
        headers = {
            "HTTP_X_BOOKING_ADMIN_KEY": "test-admin-key",
            "HTTP_X_BOOKING_BUSINESS_ID": str(self.hotel.core_business_id),
        }

        active = self.client.get("/api/v1/admin/room-types/", **headers)
        archived = self.client.get(
            "/api/v1/admin/room-types/",
            {"core_active": "false"},
            **headers,
        )

        self.assertEqual(active.status_code, 200, active.data)
        self.assertEqual(active.data["data"], [])
        self.assertEqual(archived.status_code, 200, archived.data)
        self.assertEqual(
            [item["id"] for item in archived.data["data"]],
            [self.room_type.id],
        )

    def test_ota_room_deselect_rejects_capacity_below_existing_commitments(self):
        room = PhysicalRoom.objects.create(
            hotel=self.hotel,
            room_type=self.room_type,
            core_physical_room_id=799,
            room_number="OTA-CONFLICT",
        )
        ensure_daily_inventory_for_room_type(self.room_type, start_date=self.check_in, days=2)
        payload = self.payload()
        payload["rooms"][0]["quantity"] = 1
        payload["rooms"][0]["adults"] = 2
        create_booking(payload)
        headers = {
            "HTTP_X_BOOKING_ADMIN_KEY": "test-admin-key",
            "HTTP_X_BOOKING_BUSINESS_ID": str(self.hotel.core_business_id),
        }

        response = self.client.put(
            "/api/v1/admin/ota-rooms/selection/",
            {"selected_room_ids": [], "deselected_room_ids": [room.id]},
            format="json",
            **headers,
        )
        self.assertEqual(response.status_code, 400, response.data)
        room.refresh_from_db()
        self.assertTrue(room.ota_enabled)
        self.assertIn("conflict_dates", response.data["data"])

    def test_pms_only_package_cannot_manage_ota_room_selection(self):
        self.hotel.package = Hotel.Package.PMS
        self.hotel.save(update_fields=["package"])
        response = self.client.get(
            "/api/v1/admin/ota-rooms/selection/",
            HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
            HTTP_X_BOOKING_BUSINESS_ID=str(self.hotel.core_business_id),
        )
        self.assertEqual(response.status_code, 403, response.data)

    def test_public_booking_estimate_does_not_require_contact_info(self):
        self.room_type.extra_bed_local_mmk_price = Decimal("30000")
        self.room_type.save(update_fields=["extra_bed_local_mmk_price"])
        payload = {
            "core_business_id": self.hotel.core_business_id,
            "check_in": str(self.check_in),
            "check_out": str(self.check_out),
            "guest_market": "local",
            "rooms": [{
                "core_room_type_id": self.room_type.core_room_type_id,
                "rate_plan_id": self.rate_plan.id,
                "quantity": 2,
                "adults": 4,
                "children": 0,
                "extra_beds": 1,
            }],
        }

        response = self.client.post("/api/v1/public/bookings/estimate/", payload, format="json")

        self.assertEqual(response.status_code, 200, response.data)
        data = response.data["data"]
        self.assertEqual(data["grand_total"], Decimal("380000"))
        self.assertEqual(data["formatted_grand_total"], "MMK 380,000")
        self.assertEqual(data["summary_text"], "2 Rooms x 2 Nights x 1 Extra Bed")
        self.assertEqual(data["breakfast_summary_text"], "")
        self.assertEqual(data["summary_items"][0]["label"], "2 x 2 Nights (Double Room)")
        self.assertEqual(data["summary_items"][1]["label"], "1 x Extra Bed(s)")

    def test_public_booking_estimate_echoes_guests_and_splits_breakfast_total(self):
        self.room_type.breakfast_plan_type = RoomType.BreakfastPlanType.CUSTOM_PRICE
        self.room_type.breakfast_custom_local_base_price = Decimal("10000")
        self.room_type.save(update_fields=[
            "breakfast_plan_type",
            "breakfast_custom_local_base_price",
        ])
        MealPlan.objects.create(
            hotel=self.hotel,
            core_meal_plan_id=991,
            name="Breakfast",
            included_meals=["breakfast"],
            local_base_price=Decimal("10000"),
            foreign_base_price=Decimal("15000"),
            is_default_for_room_type_breakfast=True,
        )
        guests = [{
            "name": "Myo Myo",
            "phone": "09112233445",
            "email": "myomyo@example.com",
            "nationality": "Myanmar",
            "nrc_number": "1/MaGaNa(N)112233",
            "is_primary": True,
        }]
        payload = {
            "core_business_id": self.hotel.core_business_id,
            "check_in": str(self.check_in),
            "check_out": str(self.check_out),
            "guest_market": "local",
            "guests": guests,
            "rooms": [{
                "core_room_type_id": self.room_type.core_room_type_id,
                "rate_plan_id": self.rate_plan.id,
                "quantity": 3,
                "adults": 3,
                "children": 0,
                "breakfast_selected": True,
            }],
        }

        response = self.client.post("/api/v1/public/bookings/estimate/", payload, format="json")

        self.assertEqual(response.status_code, 200, response.data)
        data = response.data["data"]
        self.assertEqual(data["guests"], guests)
        self.assertEqual(data["room_total"], Decimal("480000"))
        self.assertEqual(data["breakfast_total"], Decimal("60000"))
        self.assertEqual(data["grand_total"], Decimal("540000"))
        self.assertEqual(data["formatted_breakfast_total"], "MMK 60,000")
        self.assertEqual(data["breakfast_summary_text"], "Breakfast (3 x 2 Days)")

    def test_public_ota_estimate_and_booking_reject_extra_beds_over_room_type_limit(self):
        payload = self.payload()
        payload["check_in"] = str(payload["check_in"])
        payload["check_out"] = str(payload["check_out"])
        payload["rooms"][0]["quantity"] = 2
        payload["rooms"][0]["extra_beds"] = 3

        estimate = self.client.post(
            "/api/v1/public/bookings/estimate/", payload, format="json",
        )
        booking = self.client.post(
            "/api/v1/public/bookings/", payload, format="json",
        )

        self.assertEqual(estimate.status_code, 400, estimate.data)
        self.assertEqual(booking.status_code, 400, booking.data)
        self.assertTrue(any("at most 2 extra bed" in error for error in estimate.data["error"]))
        self.assertTrue(any("at most 2 extra bed" in error for error in booking.data["error"]))

    def test_phone_reservation_creates_confirmed_booking_without_checking_in(self):
        room = PhysicalRoom.objects.create(hotel=self.hotel, room_type=self.room_type, room_number="305")
        response = self.client.post(
            "/api/v1/admin/reservations/",
            {
                "core_business_id": self.hotel.core_business_id,
                "source": "phone",
                "source_name": "Hotel hotline",
                "check_in": str(self.check_in),
                "check_out": str(self.check_out),
                "contact_name": "Phone Guest",
                "contact_phone": "091111111",
                "guest_market": "local",
                "rooms": [{
                    "core_room_type_id": self.room_type.core_room_type_id,
                    "rate_plan_id": self.rate_plan.id,
                    "quantity": 1,
                    "adults": 2,
                    "children": 0,
                    "physical_room_ids": [room.id],
                }],
                "guests": [{"name": "Phone Guest", "is_primary": True}],
                "payment": {"payment_type": "full_payment", "provider": "cash", "status": "paid"},
            },
            format="json",
            HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
            HTTP_X_BOOKING_BUSINESS_ID=str(self.hotel.core_business_id),
        )
        self.assertEqual(response.status_code, 201, response.data)
        booking = Booking.objects.get(id=response.data["data"]["booking"]["id"])
        room.refresh_from_db()
        self.assertEqual(booking.source, Booking.Source.PMS)
        self.assertEqual(booking.status, Booking.Status.CONFIRMED)
        self.assertEqual(booking.amount_paid, booking.grand_total)
        self.assertEqual(booking.payments.get().payment_type, Payment.Type.FULL_PAYMENT)
        self.assertEqual(room.status, PhysicalRoom.Status.VACANT)
        self.assertTrue(response.data["data"]["verification"]["can_check_in"])

    def test_phone_reservation_accepts_bracket_notation_multipart_form_data(self):
        room = PhysicalRoom.objects.create(
            hotel=self.hotel,
            room_type=self.room_type,
            room_number="305-MULTIPART",
        )
        response = self.client.post(
            "/api/v1/admin/reservations/",
            {
                "check_in": str(self.check_in),
                "check_out": str(self.check_out),
                "contact_name": "Mg Mg",
                "contact_phone": "1234567890",
                "guest_market": "local",
                "adults": "1",
                "children": "0",
                "guest[0][name]": "Mg Mg",
                "guest[0][identity_type]": "nrc",
                "guest[0][nrc_number]": "/ABC(N)654321",
                "guest[0][is_primary]": "true",
                "guest[0][photo]": SimpleUploadedFile(
                    "mg-mg.jpg", b"identity-image", content_type="image/jpeg",
                ),
                "rooms[0][physical_room_id]": str(room.id),
                "rooms[0][rate_plan_id]": str(self.rate_plan.id),
                "rooms[0][adults]": "2",
                "rooms[0][children]": "0",
                "rooms[0][extra_beds]": "0",
                "rooms[0][breakfast_selected]": "false",
                "payment[payment_type]": "deposit",
                "payment[provider]": "cash",
                "payment[status]": "paid",
                "payment[amount]": "50000.00",
                "invoice_adjustments[charges][0][description]": "Laundry",
                "invoice_adjustments[charges][0][amount]": "10000.00",
                "invoice_adjustments[charges][1][description]": "",
                "invoice_adjustments[charges][1][amount]": "99999.00",
                # Some multipart clients repeat the same indexed key instead
                # of incrementing the array index. Preserve every paired row.
                "invoice_adjustments[taxes][0][description]": [
                    "Tourism Tax", "Test Tax",
                ],
                "invoice_adjustments[taxes][0][amount]": [
                    "1000.00", "2000.00",
                ],
            },
            format="multipart",
            HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
            HTTP_X_BOOKING_BUSINESS_ID=str(self.hotel.core_business_id),
        )

        self.assertEqual(response.status_code, 201, response.data)
        booking = Booking.objects.get(id=response.data["data"]["booking"]["id"])
        self.assertEqual(booking.guests.count(), 1)
        self.assertEqual(booking.payments.get().amount, Decimal("50000.00"))
        invoice = booking.invoices.get(charge_scope=Invoice.ChargeScope.PMS)
        self.assertEqual(
            invoice.charge_snapshot["manual_adjustments"]["input"]["charges"],
            [{"description": "Laundry", "amount": "10000.00"}],
        )
        self.assertEqual(
            invoice.charge_snapshot["manual_adjustments"]["input"]["taxes"],
            [
                {"description": "Tourism Tax", "amount": "1000.00"},
                {"description": "Test Tax", "amount": "2000.00"},
            ],
        )
        self.assertEqual(
            invoice.lines.get(metadata__line_type="manual_charge").description,
            "Laundry",
        )
        self.assertFalse(booking.rooms.get().breakfast_snapshot["selected"])
        self.assertEqual(
            booking.rooms.get().assignments.get().physical_room_id,
            room.id,
        )
        self.assertTrue(
            booking.guests.get().identity_documents.filter(
                document_type=GuestIdentityDocument.DocumentType.IDENTITY_PHOTO,
            ).exists()
        )

    def test_future_reservation_accepts_occupied_room_after_current_checkout(self):
        room = PhysicalRoom.objects.create(
            hotel=self.hotel,
            room_type=self.room_type,
            room_number="305-F",
        )
        current_booking = create_walk_in_booking(
            {
                "physical_room_id": room.id,
                "rate_plan_id": self.rate_plan.id,
                "check_in": self.check_in,
                "check_out": self.check_out,
                "contact_name": "Current Guest",
                "contact_phone": "091111111",
                "guest_market": "local",
                "adults": 1,
                "children": 0,
            },
            core_business_id=self.hotel.core_business_id,
            check_in_immediately=True,
        )
        room.refresh_from_db()
        self.assertEqual(current_booking.status, Booking.Status.CHECKED_IN)
        self.assertEqual(room.status, PhysicalRoom.Status.OCCUPIED)

        overlapping_payload = self.payload()
        overlapping_payload.update({
            "source": Booking.Source.PMS,
            "rooms": [{
                "core_room_type_id": self.room_type.core_room_type_id,
                "rate_plan_id": self.rate_plan.id,
                "quantity": 1,
                "adults": 1,
                "children": 0,
                "physical_room_ids": [room.id],
            }],
        })
        with self.assertRaises(ValidationError):
            create_admin_reservation(overlapping_payload)

        future_payload = self.payload()
        future_payload.update({
            "source": Booking.Source.PMS,
            "check_in": self.check_out,
            "check_out": self.check_out + timedelta(days=2),
            "rooms": [{
                "core_room_type_id": self.room_type.core_room_type_id,
                "rate_plan_id": self.rate_plan.id,
                "quantity": 1,
                "adults": 1,
                "children": 0,
                "physical_room_ids": [room.id],
            }],
        })

        future_booking = create_admin_reservation(future_payload)

        self.assertEqual(future_booking.status, Booking.Status.CONFIRMED)
        self.assertEqual(
            future_booking.rooms.get().assignments.get().physical_room_id,
            room.id,
        )
        room.refresh_from_db()
        self.assertEqual(room.status, PhysicalRoom.Status.OCCUPIED)

    def test_walk_in_check_in_accepts_identity_number_without_identity_photo(self):
        room = PhysicalRoom.objects.create(hotel=self.hotel, room_type=self.room_type, room_number="306")
        headers = {
            "HTTP_X_BOOKING_ADMIN_KEY": "test-admin-key",
            "HTTP_X_BOOKING_BUSINESS_ID": str(self.hotel.core_business_id),
            "HTTP_X_CORE_USER_ID": "501",
        }
        created = self.client.post(
            "/api/v1/admin/walk-in-booking-v2/",
            {
                "workflow": "direct_check_in",
                "physical_room_id": room.id,
                "rate_plan_id": self.rate_plan.id,
                "check_in": str(self.check_in),
                "check_out": str(self.check_out),
                "contact_name": "Walk In Guest",
                "contact_phone": "092222222",
                "guest_market": "local",
                "adults": 1,
                "children": 0,
                "guests": [{
                    "name": "Walk In Guest",
                    "nrc_number": "12/ABC(N)123456",
                    "identity_type": "nrc",
                    "identity_number": "12/ABC(N)123456",
                    "is_primary": True,
                }],
            },
            format="json",
            **headers,
        )
        self.assertEqual(created.status_code, 201, created.data)
        booking_id = created.data["data"]["booking"]["id"]
        booking = Booking.objects.get(id=booking_id)
        guest = booking.guests.get(is_primary=True)
        self.assertEqual(booking.status, Booking.Status.CONFIRMED)
        self.assertFalse(booking.payments.exists())
        self.assertFalse(PhysicalRoomActionHistory.objects.filter(
            booking=booking,
            action=PhysicalRoomActionHistory.Action.RESERVED,
        ).exists())

        checked_in = self.client.post(
            f"/api/v1/admin/bookings/{booking_id}/check-in/",
            {"verification_confirmed": True, "verification_note": "NRC checked."},
            format="json",
            **headers,
        )
        self.assertEqual(checked_in.status_code, 200, checked_in.data)
        booking.refresh_from_db()
        room.refresh_from_db()
        self.assertEqual(booking.status, Booking.Status.CHECKED_IN)
        self.assertEqual(booking.checked_in_by_core_user_id, 501)
        self.assertEqual(room.status, PhysicalRoom.Status.OCCUPIED)
        self.assertFalse(booking.guests.filter(identity_documents__isnull=False).exists())
        self.assertEqual(
            list(PhysicalRoomActionHistory.objects.filter(booking=booking).values_list("action", flat=True)),
            [PhysicalRoomActionHistory.Action.CHECKED_IN],
        )

    def test_walk_in_v2_defaults_to_reservation_and_records_reserved_action(self):
        room = PhysicalRoom.objects.create(
            hotel=self.hotel, room_type=self.room_type, room_number="306-RSV",
        )
        response = self.client.post(
            "/api/v1/admin/walk-in-booking-v2/",
            {
                "physical_room_id": room.id,
                "rate_plan_id": self.rate_plan.id,
                "check_in": str(self.check_in),
                "check_out": str(self.check_out),
                "contact_name": "Reserved Walk In Guest",
                "contact_phone": "092222223",
                "guest_market": "local",
                "adults": 1,
                "children": 0,
                "guests": [{"name": "Reserved Walk In Guest", "is_primary": True}],
            },
            format="json",
            HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
            HTTP_X_BOOKING_BUSINESS_ID=str(self.hotel.core_business_id),
            HTTP_X_CORE_USER_ID="501",
        )

        self.assertEqual(response.status_code, 201, response.data)
        booking = Booking.objects.get(id=response.data["data"]["booking"]["id"])
        event = PhysicalRoomActionHistory.objects.get(
            booking=booking,
            action=PhysicalRoomActionHistory.Action.RESERVED,
        )
        self.assertEqual(event.actor_type, PhysicalRoomActionHistory.ActorType.HOTEL_ADMIN)
        self.assertEqual(event.actor_core_user_id, 501)

    def test_walk_in_v2_reserves_occupied_room_after_current_checkout(self):
        room = PhysicalRoom.objects.create(
            hotel=self.hotel,
            room_type=self.room_type,
            room_number="306-F",
        )
        create_walk_in_booking(
            {
                "physical_room_id": room.id,
                "rate_plan_id": self.rate_plan.id,
                "check_in": self.check_in,
                "check_out": self.check_out,
                "contact_name": "Current Guest",
                "contact_phone": "091111111",
                "guest_market": "local",
                "adults": 1,
                "children": 0,
            },
            core_business_id=self.hotel.core_business_id,
            check_in_immediately=True,
        )

        future_booking = create_walk_in_booking(
            {
                "physical_room_id": room.id,
                "rate_plan_id": self.rate_plan.id,
                "check_in": self.check_out,
                "check_out": self.check_out + timedelta(days=1),
                "contact_name": "Future Guest",
                "contact_phone": "092222222",
                "guest_market": "local",
                "adults": 1,
                "children": 0,
            },
            core_business_id=self.hotel.core_business_id,
            check_in_immediately=False,
        )

        future_booking.refresh_from_db()
        room.refresh_from_db()
        self.assertEqual(future_booking.status, Booking.Status.CONFIRMED)
        self.assertEqual(room.status, PhysicalRoom.Status.OCCUPIED)
        self.assertEqual(
            future_booking.rooms.get().assignments.get().physical_room_id,
            room.id,
        )

    def test_check_in_accepts_guest_without_identity_number_or_photo(self):
        room = PhysicalRoom.objects.create(hotel=self.hotel, room_type=self.room_type, room_number="306-B")
        booking = create_walk_in_booking(
            {
                "physical_room_id": room.id,
                "rate_plan_id": self.rate_plan.id,
                "check_in": self.check_in,
                "check_out": self.check_out,
                "contact_name": "No Identity Guest",
                "contact_phone": "092222222",
                "guest_market": "local",
                "adults": 1,
                "children": 0,
                "guests": [{"name": "No Identity Guest", "is_primary": True}],
            },
            core_business_id=self.hotel.core_business_id,
            check_in_immediately=False,
        )
        headers = {
            "HTTP_X_BOOKING_ADMIN_KEY": "test-admin-key",
            "HTTP_X_BOOKING_BUSINESS_ID": str(self.hotel.core_business_id),
        }

        response = self.client.post(
            f"/api/v1/admin/bookings/{booking.id}/check-in/",
            {"verification_confirmed": True},
            format="json",
            **headers,
        )

        self.assertEqual(response.status_code, 200, response.data)
        booking.refresh_from_db()
        room.refresh_from_db()
        self.assertEqual(booking.status, Booking.Status.CHECKED_IN)
        self.assertEqual(room.status, PhysicalRoom.Status.OCCUPIED)

    def test_walk_in_v2_accepts_guest_identity_photos_in_initial_multipart_request(self):
        room = PhysicalRoom.objects.create(hotel=self.hotel, room_type=self.room_type, room_number="307")
        response = self.client.post(
            "/api/v1/admin/walk-in-booking-v2/",
            {
                "physical_room_id": room.id,
                "rate_plan_id": self.rate_plan.id,
                "check_in": str(self.check_in),
                "check_out": str(self.check_out),
                "contact_name": "Multipart Guest",
                "contact_phone": "093333333",
                "guest_market": "local",
                "adults": 1,
                "children": 0,
                "guests": '[{"name":"Multipart Guest","identity_type":"nrc","identity_number":"12/ABC(N)123456","is_primary":true}]',
                "payment": '{"payment_type":"full_payment","provider":"cash","status":"paid"}',
                "guest_identity_photo_0": SimpleUploadedFile(
                    "identity-photo.jpg", b"test-image", content_type="image/jpeg"
                ),
            },
            format="multipart",
            HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
            HTTP_X_BOOKING_BUSINESS_ID=str(self.hotel.core_business_id),
        )

        self.assertEqual(response.status_code, 201, response.data)
        booking = Booking.objects.get(id=response.data["data"]["booking"]["id"])
        guest = booking.guests.get(is_primary=True)
        document = guest.identity_documents.get(document_type="identity_photo")
        self.assertEqual(document.document_number, "12/ABC(N)123456")

    def test_walk_in_v2_prices_extra_beds_add_ons_and_full_payment(self):
        room = PhysicalRoom.objects.create(hotel=self.hotel, room_type=self.room_type, room_number="307-S")
        self.room_type.extra_bed_local_mmk_price = Decimal("10000")
        self.room_type.save(update_fields=["extra_bed_local_mmk_price"])
        add_on = AddOn.objects.create(
            hotel=self.hotel,
            code="late-service",
            name="Late Service",
            pricing_unit=AddOn.PricingUnit.PER_NIGHT,
            price=Decimal("5000"),
            currency="MMK",
        )
        response = self.client.post(
            "/api/v1/admin/walk-in-booking-v2/",
            {
                "physical_room_id": room.id,
                "rate_plan_id": self.rate_plan.id,
                "check_in": str(self.check_in),
                "check_out": str(self.check_out),
                "contact_name": "Service Guest",
                "contact_phone": "093333333",
                "guest_market": "local",
                "adults": 1,
                "children": 0,
                "extra_beds": 1,
                "guests": [{
                    "name": "Service Guest", "identity_number": "NRC-S", "is_primary": True,
                }],
                "add_ons": [{"add_on_id": add_on.id, "quantity": 1, "configuration": {}}],
                "payment": {
                    "payment_type": "full_payment", "provider": "cash", "status": "paid",
                },
            },
            format="json",
            HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
            HTTP_X_BOOKING_BUSINESS_ID=str(self.hotel.core_business_id),
        )

        self.assertEqual(response.status_code, 201, response.data)
        summary = response.data["data"]["payment_summary"]
        self.assertEqual(summary["room_total"], Decimal("180000"))
        self.assertEqual(summary["add_on_total"], Decimal("10000"))
        self.assertEqual(summary["grand_total"], Decimal("190000"))
        self.assertEqual(summary["amount_paid"], Decimal("190000"))
        self.assertEqual(summary["amount_due"], Decimal("0"))
        booking = Booking.objects.get(id=response.data["data"]["booking"]["id"])
        self.assertEqual(booking.payments.get().amount, Decimal("190000"))
        self.assertTrue(response.data["data"]["verification"]["identity_documents_complete"])

    def test_walk_in_v2_accepts_bracket_notation_guest_form_data(self):
        room = PhysicalRoom.objects.create(hotel=self.hotel, room_type=self.room_type, room_number="308")
        response = self.client.post(
            "/api/v1/admin/walk-in-booking-v2/",
            {
                "physical_room_id": room.id,
                "rate_plan_id": self.rate_plan.id,
                "check_in": str(self.check_in),
                "check_out": str(self.check_out),
                "contact_name": "Mg Mg",
                "contact_phone": "094444444",
                "guest_market": "local",
                "adults": 2,
                "children": 0,
                "guest[0][name]": "Mg Mg",
                "guest[0][nrc_number]": "12/ABC(N)123456",
                "guest[0][identity_type]": "nrc",
                "guest[0][identity_number]": "12/ABC(N)123456",
                "guest[0][is_primary]": "true",
                "guest[0][photo]": SimpleUploadedFile(
                    "mg-mg.jpg", b"first-image", content_type="image/jpeg"
                ),
                "guest[1][name]": "Su Su",
                "guest[1][nrc_number]": "12/ABC(N)654321",
                "guest[1][identity_type]": "nrc",
                "guest[1][identity_number]": "12/ABC(N)654321",
                "guest[1][is_primary]": "false",
                "guest[1][photo]": SimpleUploadedFile(
                    "su-su.jpg", b"second-image", content_type="image/jpeg"
                ),
                "payment[payment_type]": "deposit",
                "payment[provider]": "cash",
                "payment[status]": "paid",
                "payment[amount]": "100.00",
            },
            format="multipart",
            HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
            HTTP_X_BOOKING_BUSINESS_ID=str(self.hotel.core_business_id),
        )

        self.assertEqual(response.status_code, 201, response.data)
        booking = Booking.objects.get(id=response.data["data"]["booking"]["id"])
        self.assertEqual(booking.guests.count(), 2)
        self.assertEqual(booking.guests.filter(identity_documents__document_type="identity_photo").count(), 2)
        self.assertTrue(booking.guests.get(name="Mg Mg").is_primary)
        payment = booking.payments.get()
        self.assertEqual(payment.payment_type, Payment.Type.DEPOSIT)
        self.assertEqual(payment.amount, Decimal("100.00"))

    def test_public_booking_estimate_includes_paid_meal_plan_supplement(self):
        meal_plan = MealPlan.objects.create(
            hotel=self.hotel,
            core_meal_plan_id=403,
            name="Breakfast",
            included_meals=["breakfast"],
            local_base_price=Decimal("20000"),
            foreign_base_price=Decimal("30000"),
        )
        link = RoomTypeMealPlan.objects.create(
            room_type=self.room_type,
            meal_plan=meal_plan,
            is_included=False,
            is_guest_selectable=True,
        )
        payload = {
            "core_business_id": self.hotel.core_business_id,
            "check_in": str(self.check_in),
            "check_out": str(self.check_out),
            "guest_market": "local",
            "rooms": [{
                "core_room_type_id": self.room_type.core_room_type_id,
                "rate_plan_id": self.rate_plan.id,
                "meal_plan_link_id": link.id,
                "quantity": 2,
                "adults": 4,
                "children": 0,
            }],
        }

        response = self.client.post("/api/v1/public/bookings/estimate/", payload, format="json")

        self.assertEqual(response.status_code, 200, response.data)
        data = response.data["data"]
        self.assertEqual(data["grand_total"], Decimal("400000"))
        self.assertEqual(data["rooms"][0]["meal_plan_total"], Decimal("80000"))
        self.assertEqual(data["rooms"][0]["meal_plan"]["name"], "Breakfast")
        self.assertEqual(data["summary_items"][1]["type"], "meal_plan")

    def test_global_availability_returns_rooms_from_multiple_hotels(self):
        cancellation_policy = {"type": "non_refundable"}
        self.hotel.core_snapshot = {"hotel_cancellation_policy": cancellation_policy}
        self.hotel.save(update_fields=["core_snapshot"])
        second_hotel = Hotel.objects.create(
            core_business_id=88,
            name="Yangon Riverside Hotel",
            address="Yangon",
        )
        second_room_type = RoomType.objects.create(
            hotel=second_hotel,
            core_room_type_id=401,
            name="River View Room",
            max_adults=2,
            max_children=1,
            max_occupancy=3,
            default_inventory=2,
        )
        RatePlan.objects.create(
            room_type=second_room_type,
            code="local-standard",
            name="Local Standard",
            guest_market=RatePlan.GuestMarket.LOCAL,
            currency="MMK",
            default_price=Decimal("90000"),
        )
        response = self.client.get(
            "/api/v1/public/search/availability/",
            {
                "check_in": self.check_in,
                "check_out": self.check_out,
                "adults": 2,
                "children": 0,
                "guest_market": "local",
            },
        )
        self.assertEqual(response.status_code, 200, response.data)
        results = response.data["data"]["results"]
        self.assertEqual(response.data["data"]["pagination"]["total"], 2)
        self.assertEqual(
            {item["hotel"]["core_business_id"] for item in results},
            {77, 88},
        )
        self.assertNotIn("access_snapshot", results[0]["hotel"])
        first_result = next(item for item in results if item["hotel"]["core_business_id"] == 77)
        self.assertEqual(first_result["room_types"][0]["cancellation_policy"], cancellation_policy)
        second_result = next(item for item in results if item["hotel"]["core_business_id"] == 88)
        self.assertEqual(second_result["room_types"][0]["rate_plans"][0]["total"], Decimal("180000"))

    def test_global_availability_can_search_business_name_or_address(self):
        response = self.client.get(
            "/api/v1/public/search/availability/",
            {
                "check_in": self.check_in,
                "check_out": self.check_out,
                "adults": 2,
                "guest_market": "local",
                "q": "Boston",
            },
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["data"]["pagination"]["total"], 1)
        self.assertEqual(response.data["data"]["results"][0]["hotel"]["core_business_id"], 77)

    def test_global_availability_validates_date_range(self):
        response = self.client.get(
            "/api/v1/public/search/availability/",
            {"check_in": self.check_out, "check_out": self.check_in},
        )
        self.assertEqual(response.status_code, 400)

    def test_public_add_ons_only_returns_active_hotel_items(self):
        AddOn.objects.create(hotel=self.hotel, code="airport-pickup", name="Airport Pickup", price=Decimal("30000"))
        response = self.client.get(f"/api/v1/public/hotels/{self.hotel.core_business_id}/add-ons/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["data"][0]["code"], "airport-pickup")

    def test_admin_add_on_templates_and_default_schema(self):
        headers = {
            "HTTP_X_BOOKING_ADMIN_KEY": "test-admin-key",
            "HTTP_X_BOOKING_BUSINESS_ID": str(self.hotel.core_business_id),
        }
        templates = self.client.get("/api/v1/admin/add-on-templates/", **headers)
        self.assertEqual(templates.status_code, 200, templates.data)
        airport = next(item for item in templates.data["data"] if item["type"] == "airport_pickup")
        self.assertEqual(airport["configuration_schema"]["fields"][0]["key"], "airport_name")

        created = self.client.post(
            "/api/v1/admin/add-ons/",
            {
                "hotel": self.hotel.id,
                "service_type": "airport_pickup",
                "code": "airport-transfer",
                "name": "Airport Transfer",
                "pricing_unit": "per_booking",
                "price": "30000.00",
                "currency": "MMK",
            },
            format="json",
            **headers,
        )
        self.assertEqual(created.status_code, 201, created.data)
        self.assertEqual(created.data["data"]["configuration_schema"], airport["configuration_schema"])

    def test_booking_validates_required_add_on_configuration(self):
        add_on = AddOn.objects.create(
            hotel=self.hotel,
            service_type="airport_pickup",
            code="airport-transfer",
            name="Airport Transfer",
            pricing_unit=AddOn.PricingUnit.PER_BOOKING,
            price=Decimal("30000"),
            configuration_schema=AddOnTemplate.objects.get(code="airport_pickup", version=1).configuration_schema,
        )
        payload = self.payload()
        payload["check_in"] = str(payload["check_in"])
        payload["check_out"] = str(payload["check_out"])
        payload["add_ons"] = [{"add_on_id": add_on.id, "quantity": 1, "configuration": {}}]
        invalid = self.client.post("/api/v1/public/bookings/", payload, format="json")
        self.assertEqual(invalid.status_code, 400, invalid.data)
        self.assertTrue(any("airport_name" in error for error in invalid.data["error"]))

        payload["add_ons"][0]["configuration"] = {
            "airport_name": "Yangon International Airport",
            "flight_number": "8M-301",
            "arrival_date": str(self.check_in),
            "arrival_time": "10:30",
        }
        valid = self.client.post("/api/v1/public/bookings/", payload, format="json")
        self.assertEqual(valid.status_code, 201, valid.data)
        self.assertEqual(valid.data["data"]["add_on_total"], 30000.0)

    def test_hotel_requests_template_and_superadmin_approves_it(self):
        hotel_headers = {
            "HTTP_X_BOOKING_ADMIN_KEY": "test-admin-key",
            "HTTP_X_BOOKING_BUSINESS_ID": str(self.hotel.core_business_id),
            "HTTP_X_CORE_USER_ID": "501",
        }
        requested = self.client.post(
            "/api/v1/admin/add-on-template-requests/",
            {
                "requested_name": "Spa Appointment",
                "description": "Let guests select a spa time.",
                "suggested_pricing_units": ["per_unit"],
                "suggested_schema": {
                    "version": 1,
                    "fields": [{"key": "appointment_time", "label": "Appointment Time", "type": "time", "required": True}],
                },
            },
            format="json",
            **hotel_headers,
        )
        self.assertEqual(requested.status_code, 201, requested.data)
        request_id = requested.data["data"]["id"]
        self.assertEqual(requested.data["data"]["core_business_id"], self.hotel.core_business_id)
        self.assertEqual(requested.data["data"]["requested_by_core_user_id"], 501)

        approved = self.client.post(
            f"/api/v1/superadmin/add-on-template-requests/{request_id}/approve/",
            {"code": "spa-appointment", "admin_note": "Approved for all hotels."},
            format="json",
            HTTP_AUTHORIZATION=f"Bearer {self.core_access_token()}",
        )
        self.assertEqual(approved.status_code, 200, approved.data)
        self.assertEqual(approved.data["data"]["status"], AddOnTemplateRequest.Status.APPROVED)
        template = AddOnTemplate.objects.get(code="spa-appointment", status=AddOnTemplate.Status.PUBLISHED)
        self.assertEqual(template.version, 1)
        self.assertEqual(template.created_by_core_user_id, 9001)

    def test_superadmin_publishes_new_template_version(self):
        original = AddOnTemplate.objects.get(code="airport_pickup", version=1)
        created = self.client.post(
            "/api/v1/superadmin/add-on-templates/",
            {
                "code": "airport_pickup",
                "name": "Airport Pickup v2",
                "allowed_pricing_units": ["per_booking"],
                "configuration_schema": original.configuration_schema,
            },
            format="json",
            HTTP_AUTHORIZATION=f"Bearer {self.core_access_token()}",
        )
        self.assertEqual(created.status_code, 201, created.data)
        self.assertEqual(created.data["data"]["version"], 2)
        self.assertEqual(created.data["data"]["status"], AddOnTemplate.Status.DRAFT)
        published = self.client.post(
            f"/api/v1/superadmin/add-on-templates/{created.data['data']['id']}/publish/",
            {},
            format="json",
            HTTP_AUTHORIZATION=f"Bearer {self.core_access_token()}",
        )
        self.assertEqual(published.status_code, 200, published.data)
        original.refresh_from_db()
        self.assertEqual(original.status, AddOnTemplate.Status.ARCHIVED)

    def test_booking_superadmin_rejects_non_superadmin_core_token(self):
        response = self.client.get(
            "/api/v1/superadmin/add-on-template-requests/",
            HTTP_AUTHORIZATION=f"Bearer {self.core_access_token(is_superuser=False, user_id=501)}",
        )
        self.assertEqual(response.status_code, 403, response.data)

    def test_public_booking_flow_and_private_detail_token(self):
        self.hotel.core_snapshot = {
            "hotel_cancellation_policy": {"type": "free_full_refund"},
            "email": "hotel@example.com",
            "latitude": 16.8661,
            "longitude": 96.1951,
        }
        self.hotel.save(update_fields=["core_snapshot"])
        payload = self.payload()
        payload["check_in"] = str(payload["check_in"])
        payload["check_out"] = str(payload["check_out"])
        response = self.client.post("/api/v1/public/bookings/", payload, format="json", HTTP_IDEMPOTENCY_KEY="api-key")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertRegex(response.data["data"]["booking_code"], r"^[A-Z0-9]{6}$")
        self.assertEqual(response.data["data"]["source"], Booking.Source.OTA)
        token = response.data["data"]["public_token"]
        detail = self.client.get(f"/api/v1/public/bookings/{token}/")
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(detail.data["data"]["contact_name"], "Myo Myo")
        self.assertEqual(detail.data["data"]["booking_code"], response.data["data"]["booking_code"])
        self.assertEqual(detail.data["data"]["source"], Booking.Source.OTA)
        self.assertEqual(detail.data["data"]["hotel"], {
            "name": self.hotel.name,
            "phone": self.hotel.phone,
            "email": "hotel@example.com",
            "latitude": 16.8661,
            "longitude": 96.1951,
            "image": self.hotel.cover_image_url,
            "address": self.hotel.address,
            "check_in_time": "12:00:00",
            "check_out_time": "12:00:00",
        })
        self.assertEqual(
            detail.data["data"]["hotel_cancellation_policy"],
            {"type": "full_refund", "name": "Fully Refund"},
        )

    def test_admin_booking_detail_exposes_room_breakfast_and_extra_bed_selection(self):
        booking, _created = create_booking(self.payload(), "room-selection-detail")
        booking_room = booking.rooms.get()
        booking_room.breakfast_snapshot = {"selected": True, "included": False}
        booking_room.extra_beds = 2
        booking_room.save(update_fields=["breakfast_snapshot", "extra_beds"])

        response = self.client.get(
            f"/api/v1/admin/bookings/{booking.id}/",
            HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
            HTTP_X_BOOKING_BUSINESS_ID=str(self.hotel.core_business_id),
        )

        self.assertEqual(response.status_code, 200, response.data)
        room = response.data["data"]["rooms"][0]
        self.assertTrue(room["breakfast_selected"])
        self.assertEqual(room["breakfast"], {
            "selected": True,
            "included": False,
        })
        self.assertEqual(room["extra_bed_count"], 2)
        self.assertEqual(room["extra_beds"], 2)

    def test_my_bookings_only_lists_paid_confirmed_bookings(self):
        from booking.authentication import CoreJWTUser
        payload = self.payload()
        payload["rooms"][0].update(quantity=1, adults=1)
        pending, _ = create_booking({**payload, "booked_by_core_user_id": 501})
        confirmed, _ = create_booking({**payload, "booked_by_core_user_id": 501})
        Booking.objects.filter(pk=confirmed.pk).update(status=Booking.Status.CONFIRMED)
        self.client.force_authenticate(CoreJWTUser(id=501))
        url = "/api/v1/public/my-bookings/"
        self.assertEqual(self.client.get(url).data["data"]["bookings"], [])
        Payment.objects.create(
            booking=confirmed, provider=Payment.Provider.COUPON,
            amount=0, currency="MMK", status=Payment.Status.PAID,
        )
        Payment.objects.create(
            booking=confirmed, provider=Payment.Provider.CASH,
            amount=100, currency="MMK", status=Payment.Status.PAID,
        )
        result = self.client.get(url)
        self.assertEqual(result.data["data"]["count"], 1)
        self.assertEqual(result.data["data"]["bookings"][0]["id"], str(confirmed.pk))
        self.assertEqual(self.client.get(url + "?status=pending_payment").data["data"]["count"], 0)

    def test_delete_my_booking_only_hides_it_for_the_booker(self):
        booking, _ = create_booking({**self.payload(), "booked_by_core_user_id": 501})
        record_payment(booking, {"provider": Payment.Provider.CASH, "amount": booking.grand_total})
        booking.refresh_from_db()
        history_url = "/api/v1/public/my-bookings/"
        delete_url = f"{history_url}{booking.id}/"
        owner = {"HTTP_AUTHORIZATION": f"Bearer {self.core_access_token(user_id=501)}"}
        other = {"HTTP_AUTHORIZATION": f"Bearer {self.core_access_token(user_id=502)}"}
        self.assertEqual(self.client.get(history_url, **owner).data["data"]["count"], 1)
        self.assertEqual(self.client.delete(delete_url, **other).status_code, 404)
        for _ in range(2):
            self.assertEqual(self.client.delete(delete_url, **owner).status_code, 204)
        self.assertEqual(self.client.get(history_url, **owner).data["data"]["bookings"], [])

        detail = self.client.get(
            f"/api/v1/admin/bookings/{booking.id}/",
            HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
            HTTP_X_BOOKING_BUSINESS_ID=str(self.hotel.core_business_id),
        )
        self.assertEqual(detail.status_code, 200, detail.data)
        self.assertEqual(detail.data["data"]["status"], booking.status)
        self.assertNotIn("hidden_from_my_bookings", detail.data["data"])

    def test_logged_in_user_can_list_bookings_they_created(self):
        self.hotel.cover_image_url = "https://staging-api.visit77.com/media/business_profile/hotel.jpg"
        self.hotel.save(update_fields=["cover_image_url"])
        self.room_type.core_snapshot = {
            **(self.room_type.core_snapshot or {}),
            "business": {"tier": "premium"},
            "photos": [
                {"id": 101, "image": "https://example.com/room-1.jpg", "is_cover": True},
                {"id": 102, "image": "https://example.com/room-2.jpg", "is_cover": False},
            ],
        }
        self.room_type.save(update_fields=["core_snapshot"])
        payload = self.payload()
        payload["check_in"] = str(payload["check_in"])
        payload["check_out"] = str(payload["check_out"])
        payload["rooms"][0]["quantity"] = 1
        payload["rooms"][0]["adults"] = 1
        created = self.client.post(
            "/api/v1/public/bookings/",
            payload,
            format="json",
            HTTP_AUTHORIZATION=f"Bearer {self.core_access_token(user_id=501)}",
        )
        self.assertEqual(created.status_code, 201, created.data)
        booking = Booking.objects.get(id=created.data["data"]["id"])
        self.assertEqual(booking.booked_by_core_user_id, 501)
        record_payment(booking, {"provider": Payment.Provider.CASH, "amount": booking.grand_total})

        history = self.client.get(
            "/api/v1/public/my-bookings/",
            HTTP_AUTHORIZATION=f"Bearer {self.core_access_token(user_id=501)}",
        )
        self.assertEqual(history.status_code, 200, history.data)
        self.assertEqual(history.data["data"]["count"], 1)
        self.assertEqual(history.data["data"]["bookings"][0]["id"], str(booking.id))
        self.assertEqual(history.data["data"]["bookings"][0]["total_adults"], 1)
        self.assertEqual(history.data["data"]["bookings"][0]["total_children"], payload["rooms"][0].get("children", 0))
        self.assertEqual(history.data["data"]["bookings"][0]["history_status"], "upcoming")
        self.assertEqual(
            history.data["data"]["bookings"][0]["hotel"]["cover_image_url"],
            "/media/business_profile/hotel.jpg",
        )
        self.assertNotIn("image", history.data["data"]["bookings"][0]["hotel"])
        self.assertNotIn("cover_path", history.data["data"]["bookings"][0]["hotel"])
        self.assertEqual(
            history.data["data"]["bookings"][0]["hotel"]["subscription_tier"],
            "premium",
        )
        self.assertEqual(
            history.data["data"]["bookings"][0]["rooms"][0]["photos"],
            self.room_type.core_snapshot["photos"],
        )
        self.assertNotIn(
            "room_type_images",
            history.data["data"]["bookings"][0]["rooms"][0],
        )

        upcoming = self.client.get(
            "/api/v1/public/my-bookings/?history_status=upcoming",
            HTTP_AUTHORIZATION=f"Bearer {self.core_access_token(user_id=501)}",
        )
        self.assertEqual(upcoming.status_code, 200, upcoming.data)
        self.assertEqual(upcoming.data["data"]["count"], 1)

        completed = self.client.get(
            "/api/v1/public/my-bookings/?history_status=completed",
            HTTP_AUTHORIZATION=f"Bearer {self.core_access_token(user_id=501)}",
        )
        self.assertEqual(completed.status_code, 200, completed.data)
        self.assertEqual(completed.data["data"]["count"], 0)

        booking.check_in = timezone.localdate()
        booking.check_out = timezone.localdate() + timedelta(days=1)
        booking.save(update_fields=["check_in", "check_out"])
        active = self.client.get(
            "/api/v1/public/my-bookings/?history_status=active",
            HTTP_AUTHORIZATION=f"Bearer {self.core_access_token(user_id=501)}",
        )
        self.assertEqual(active.data["data"]["bookings"][0]["history_status"], "active")

        booking.status = Booking.Status.CHECKED_OUT
        booking.save(update_fields=["status"])
        completed = self.client.get(
            "/api/v1/public/my-bookings/?history_status=completed",
            HTTP_AUTHORIZATION=f"Bearer {self.core_access_token(user_id=501)}",
        )
        self.assertEqual(completed.data["data"]["bookings"][0]["history_status"], "completed")

        booking.status = Booking.Status.CANCELED
        booking.save(update_fields=["status"])
        cancelled = self.client.get(
            "/api/v1/public/my-bookings/?history_status=cancelled",
            HTTP_AUTHORIZATION=f"Bearer {self.core_access_token(user_id=501)}",
        )
        self.assertEqual(cancelled.data["data"]["bookings"][0]["history_status"], "cancelled")

        other_user = self.client.get(
            "/api/v1/public/my-bookings/",
            HTTP_AUTHORIZATION=f"Bearer {self.core_access_token(user_id=502)}",
        )
        self.assertEqual(other_user.status_code, 200, other_user.data)
        self.assertEqual(other_user.data["data"]["count"], 0)

    def test_hotel_guest_list_and_stay_history_filter_ota_and_pms(self):
        room = PhysicalRoom.objects.create(
            hotel=self.hotel,
            room_type=self.room_type,
            core_physical_room_id=99201,
            room_number="GUEST-301",
        )

        def create_stay(reference, source, status, check_in):
            booking = Booking.objects.create(
                reference=reference,
                hotel=self.hotel,
                status=status,
                source=source,
                check_in=check_in,
                check_out=check_in + timedelta(days=2),
                contact_name="History Guest",
                contact_phone="09123456789",
            )
            guest = Guest.objects.create(
                booking=booking,
                name="History Guest",
                phone="09123456789",
                is_primary=True,
            )
            profile = sync_guest_profile(guest)
            booking_room = BookingRoom.objects.create(
                booking=booking,
                room_type=self.room_type,
                rate_plan=self.rate_plan,
            )
            assignment = RoomAssignment.objects.create(
                booking_room=booking_room,
                physical_room=room,
            )
            if status == Booking.Status.CHECKED_OUT:
                RoomAssignment.objects.filter(id=assignment.id).update(released_at=timezone.now())
            return booking, profile

        ota_booking, profile = create_stay(
            "GUEST-OTA-HISTORY", Booking.Source.OTA, Booking.Status.CHECKED_OUT,
            self.check_in - timedelta(days=5),
        )
        pms_booking, pms_profile = create_stay(
            "GUEST-PMS-UPCOMING", Booking.Source.PMS, Booking.Status.CONFIRMED,
            self.check_in + timedelta(days=5),
        )
        self.assertEqual(profile.id, pms_profile.id)
        headers = {
            "HTTP_X_BOOKING_ADMIN_KEY": "test-admin-key",
            "HTTP_X_BOOKING_BUSINESS_ID": str(self.hotel.core_business_id),
        }

        ota_list = self.client.get("/api/v1/admin/guests/", {"source": "ota"}, **headers)
        self.assertEqual(ota_list.status_code, 200, ota_list.data)
        self.assertEqual(ota_list.data["data"]["count"], 1)
        self.assertEqual(ota_list.data["data"]["guests"][0]["sources"], ["ota"])
        self.assertEqual(ota_list.data["data"]["guests"][0]["stay_history_count"], 1)

        pms_history = self.client.get(
            f"/api/v1/admin/guests/{profile.id}/stay-history/",
            {"source": "pms"},
            **headers,
        )
        self.assertEqual(pms_history.status_code, 200, pms_history.data)
        self.assertEqual(len(pms_history.data["data"]["upcoming_stays"]), 1)
        self.assertEqual(pms_history.data["data"]["upcoming_stays"][0]["booking_id"], str(pms_booking.id))
        self.assertEqual(pms_history.data["data"]["stay_history"], [])

        ota_history = self.client.get(
            f"/api/v1/admin/guests/{profile.id}/stay-history/",
            {"source": "ota"},
            **headers,
        )
        self.assertEqual(len(ota_history.data["data"]["stay_history"]), 1)
        self.assertEqual(ota_history.data["data"]["stay_history"][0]["booking_id"], str(ota_booking.id))

    def test_admin_booking_list_filters_by_booking_source(self):
        ota_booking = Booking.objects.create(
            reference="OTA-FILTER-1",
            hotel=self.hotel,
            source=Booking.Source.OTA,
            source_name="OTA",
            check_in=self.check_in,
            check_out=self.check_out,
            contact_name="OTA Guest",
            contact_phone="091111111",
        )
        Booking.objects.create(
            reference="PMS-FILTER-1",
            hotel=self.hotel,
            source=Booking.Source.PMS,
            source_name="PMS",
            check_in=self.check_in,
            check_out=self.check_out,
            contact_name="PMS Guest",
            contact_phone="092222222",
        )
        booking_room = BookingRoom.objects.create(
            booking=ota_booking,
            room_type=self.room_type,
            rate_plan=self.rate_plan,
        )
        physical_room = PhysicalRoom.objects.create(
            hotel=self.hotel,
            room_type=self.room_type,
            core_physical_room_id=99001,
            room_number="OTA-ASSIGNED-01",
            floor="9",
            building="Main Building",
        )
        assignment = RoomAssignment.objects.create(
            booking_room=booking_room,
            physical_room=physical_room,
        )

        response = self.client.get(
            "/api/v1/admin/bookings/",
            {"source": Booking.Source.OTA},
            HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
            HTTP_X_BOOKING_BUSINESS_ID=str(self.hotel.core_business_id),
        )

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual([item["id"] for item in response.data["data"]], [str(ota_booking.id)])
        self.assertEqual(response.data["data"][0]["source"], Booking.Source.OTA)
        assigned_room = response.data["data"][0]["rooms"][0]["assigned_physical_rooms"][0]
        self.assertEqual(assigned_room["assignment_id"], assignment.id)
        self.assertEqual(assigned_room["id"], physical_room.id)
        self.assertEqual(assigned_room["core_physical_room_id"], physical_room.core_physical_room_id)
        self.assertEqual(assigned_room["room_number"], "OTA-ASSIGNED-01")
        self.assertEqual(assigned_room["floor"], "9")
        self.assertEqual(assigned_room["building"], "Main Building")

    def test_ota_reservation_is_presented_as_ota_in_room_action_history(self):
        room = PhysicalRoom.objects.create(
            hotel=self.hotel,
            room_type=self.room_type,
            room_number="OTA-HIST-01",
            core_physical_room_id=99101,
        )
        booking = Booking.objects.create(
            reference="OTA-HISTORY-1",
            hotel=self.hotel,
            status=Booking.Status.CONFIRMED,
            source=Booking.Source.OTA,
            source_name="OTA",
            check_in=self.check_in,
            check_out=self.check_out,
            contact_name="OTA History Guest",
            contact_phone="093333333",
        )
        PhysicalRoomActionHistory.objects.create(
            physical_room=room,
            booking=booking,
            action=PhysicalRoomActionHistory.Action.RESERVED,
            actor_type=PhysicalRoomActionHistory.ActorType.OTA,
        )

        response = self.client.get(
            f"/api/v1/admin/physical-rooms/{room.core_physical_room_id}/history/",
            HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
            HTTP_X_BOOKING_BUSINESS_ID=str(self.hotel.core_business_id),
        )

        self.assertEqual(response.status_code, 200, response.data)
        event = response.data["data"][0]
        self.assertEqual(event["action"], "ota")
        self.assertEqual(event["raw_action"], PhysicalRoomActionHistory.Action.RESERVED)
        self.assertEqual(event["action_label"], "OTA")
        self.assertEqual(event["source"], Booking.Source.OTA)
        self.assertEqual(event["source_name"], "OTA")
        self.assertEqual(event["source_label"], "OTA")
        self.assertEqual(event["booking_source"], Booking.Source.OTA)
        self.assertEqual(event["booking_source_label"], "OTA")
        self.assertEqual(event["booking_code"], booking.booking_code)
        self.assertIn("invoice_url", event)
        self.assertIn("receipt_url", event)

    def test_room_history_invoice_url_tracks_activity_for_each_milestone(self):
        room = PhysicalRoom.objects.create(
            hotel=self.hotel,
            room_type=self.room_type,
            room_number="PMS-HIST-INVOICE",
            core_physical_room_id=99103,
        )
        booking = create_admin_reservation({
            **self.payload(),
            "source": Booking.Source.PMS,
            "rooms": [{
                "core_room_type_id": self.room_type.core_room_type_id,
                "rate_plan_id": self.rate_plan.id,
                "quantity": 1,
                "adults": 1,
                "children": 0,
                "extra_beds": 0,
            }],
            "payment": {
                "payment_type": Payment.Type.DEPOSIT,
                "provider": Payment.Provider.CASH,
                "status": Payment.Status.PAID,
                "amount": Decimal("50000"),
            },
        })
        original = booking.invoices.get(invoice_type=Invoice.Type.ROOM_BOOKING)
        PhysicalRoomActionHistory.objects.create(
            physical_room=room,
            booking=booking,
            action=PhysicalRoomActionHistory.Action.RESERVED,
        )
        record_payment(booking, {
            "invoice_id": original.id,
            "payment_type": Payment.Type.BALANCE,
            "provider": Payment.Provider.CASH,
            "status": Payment.Status.PAID,
            "amount": original.balance,
        }, auto_assign=False)
        PhysicalRoomActionHistory.objects.create(
            physical_room=room,
            booking=booking,
            action=PhysicalRoomActionHistory.Action.CHECKED_IN,
        )
        damage = create_invoice(
            booking,
            Invoice.Type.DAMAGE,
            [{
                "description": "Broken lamp",
                "quantity": 1,
                "unit_price": Decimal("20000"),
            }],
            note="Checkout damage",
            charge_scope=Invoice.ChargeScope.PMS,
        )
        PhysicalRoomActionHistory.objects.create(
            physical_room=room,
            booking=booking,
            action=PhysicalRoomActionHistory.Action.CHECKED_OUT,
            metadata={"_history_invoice_id": str(damage.id)},
        )

        response = self.client.get(
            f"/api/v1/admin/physical-rooms/{room.core_physical_room_id}/history/",
            HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
            HTTP_X_BOOKING_BUSINESS_ID=str(self.hotel.core_business_id),
        )

        self.assertEqual(response.status_code, 200, response.data)
        events = {item["raw_action"]: item for item in response.data["data"]}
        original_url = (
            f"/api/v1/public/bookings/{booking.public_token}/"
            f"invoices/{original.id}/pdf/"
        )
        self.assertEqual(events["reserved"]["invoice_url"], original_url)
        self.assertEqual(events["checked_in"]["invoice_url"], original_url)
        self.assertEqual(
            events["checked_out"]["invoice_url"],
            f"/api/v1/public/bookings/{booking.public_token}/invoices/{damage.id}/pdf/",
        )
        self.assertNotIn("_history_invoice_id", events["checked_out"]["metadata"])

    def test_room_history_check_in_has_no_invoice_url_without_invoice_activity(self):
        room = PhysicalRoom.objects.create(
            hotel=self.hotel,
            room_type=self.room_type,
            room_number="PMS-HIST-NO-ACTIVITY",
            core_physical_room_id=99104,
        )
        booking = create_admin_reservation({
            **self.payload(),
            "source": Booking.Source.PMS,
            "rooms": [{
                "core_room_type_id": self.room_type.core_room_type_id,
                "rate_plan_id": self.rate_plan.id,
                "quantity": 1,
                "adults": 1,
                "children": 0,
                "extra_beds": 0,
            }],
            "payment": {
                "payment_type": Payment.Type.FULL_PAYMENT,
                "provider": Payment.Provider.CASH,
                "status": Payment.Status.PAID,
            },
        })
        PhysicalRoomActionHistory.objects.create(
            physical_room=room,
            booking=booking,
            action=PhysicalRoomActionHistory.Action.RESERVED,
        )
        PhysicalRoomActionHistory.objects.create(
            physical_room=room,
            booking=booking,
            action=PhysicalRoomActionHistory.Action.CHECKED_IN,
        )

        response = self.client.get(
            f"/api/v1/admin/physical-rooms/{room.core_physical_room_id}/history/",
            HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
            HTTP_X_BOOKING_BUSINESS_ID=str(self.hotel.core_business_id),
        )

        self.assertEqual(response.status_code, 200, response.data)
        events = {item["raw_action"]: item for item in response.data["data"]}
        self.assertIsNotNone(events["reserved"]["invoice_url"])
        self.assertIsNone(events["checked_in"]["invoice_url"])

    def test_physical_room_active_invoices_are_sorted_by_check_in(self):
        room = PhysicalRoom.objects.create(
            hotel=self.hotel,
            room_type=self.room_type,
            room_number="ACTIVE-INVOICE-ROOM",
            core_physical_room_id=99102,
        )

        def assigned_paid_booking(reference, check_in, status):
            booking = Booking.objects.create(
                reference=reference,
                hotel=self.hotel,
                status=status,
                source=Booking.Source.OTA,
                check_in=check_in,
                check_out=check_in + timedelta(days=1),
                contact_name=f"{reference} Guest",
                contact_phone="091111111",
                grand_total=Decimal("80000"),
            )
            booking_room = BookingRoom.objects.create(
                booking=booking,
                room_type=self.room_type,
                rate_plan=self.rate_plan,
                quantity=1,
                adults=1,
                total=Decimal("80000"),
            )
            RoomAssignment.objects.create(
                booking_room=booking_room,
                physical_room=room,
            )
            payment = record_payment(booking, {
                "provider": Payment.Provider.CASH,
                "amount": booking.grand_total,
                "status": Payment.Status.PAID,
            })
            return booking, payment

        later, later_payment = assigned_paid_booking(
            "LATER-STAY", self.check_in + timedelta(days=3), Booking.Status.CONFIRMED,
        )
        earlier, earlier_payment = assigned_paid_booking(
            "EARLIER-STAY", self.check_in, Booking.Status.CHECKED_IN,
        )
        Guest.objects.create(
            booking=earlier,
            name="Primary Invoice Guest",
            phone="099999999",
            email="primary@example.com",
            is_primary=True,
        )
        response = self.client.get(
            f"/api/v1/admin/physical-rooms/{room.core_physical_room_id}/active-invoices/",
            HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
            HTTP_X_BOOKING_BUSINESS_ID=str(self.hotel.core_business_id),
        )

        self.assertEqual(response.status_code, 200, response.data)
        data = response.data["data"]
        self.assertEqual(data["ordering"], "check_in")
        self.assertEqual(
            [item["booking_reference"] for item in data["records"]],
            ["EARLIER-STAY", "LATER-STAY"],
        )
        self.assertEqual(
            [item["reservation_status"] for item in data["records"]],
            ["occupied", "reserved"],
        )
        first = data["records"][0]
        self.assertEqual(first["contact_name"], "Primary Invoice Guest")
        self.assertEqual(first["contact_phone"], "099999999")
        self.assertEqual(first["contact_email"], "primary@example.com")
        self.assertEqual(
            first["invoice_url"],
            f"/api/v1/public/bookings/{earlier.public_token}/invoices/{earlier_payment.invoice_id}/pdf/",
        )
        self.assertEqual(
            first["receipt_url"],
            f"/api/v1/public/bookings/{earlier.public_token}/receipts/{earlier_payment.id}/pdf/",
        )
        self.assertTrue(first["invoices"][0]["invoice_pdf_url"].endswith(
            f"/api/v1/public/bookings/{earlier.public_token}/invoices/{earlier_payment.invoice_id}/pdf/"
        ))

    def test_public_booking_form_data_parses_meal_plan_ids_json_string(self):
        breakfast = MealPlan.objects.create(
            hotel=self.hotel,
            core_meal_plan_id=8801,
            name="Multipart Breakfast",
            plan_type=MealPlan.PlanType.PACKAGE,
            local_base_price=Decimal("10000"),
        )
        dinner = MealPlan.objects.create(
            hotel=self.hotel,
            core_meal_plan_id=8802,
            name="Multipart Dinner",
            plan_type=MealPlan.PlanType.PACKAGE,
            local_base_price=Decimal("20000"),
        )
        payload = self.payload()
        response = self.client.post(
            "/api/v1/public/bookings/",
            {
                "core_business_id": str(payload["core_business_id"]),
                "check_in": str(payload["check_in"]),
                "check_out": str(payload["check_out"]),
                "contact_name": payload["contact_name"],
                "contact_phone": payload["contact_phone"],
                "guest_market": payload["guest_market"],
                "rooms[0][core_room_type_id]": str(payload["rooms"][0]["core_room_type_id"]),
                "rooms[0][rate_plan_id]": str(payload["rooms"][0]["rate_plan_id"]),
                "rooms[0][quantity]": str(payload["rooms"][0]["quantity"]),
                "rooms[0][adults]": str(payload["rooms"][0]["adults"]),
                "rooms[0][children]": str(payload["rooms"][0]["children"]),
                "rooms[0][meal_plan_ids]": f"[{breakfast.id},{dinner.id}]",
            },
            format="multipart",
        )

        self.assertEqual(response.status_code, 201, response.data)
        booking = Booking.objects.get(id=response.data["data"]["id"])
        self.assertEqual(
            [item["meal_plan_id"] for item in booking.rooms.get().meal_plan_snapshots],
            [breakfast.id, dinner.id],
        )

    def test_public_booking_form_data_rejects_non_list_meal_plan_ids(self):
        payload = self.payload()
        response = self.client.post(
            "/api/v1/public/bookings/",
            {
                "core_business_id": str(payload["core_business_id"]),
                "check_in": str(payload["check_in"]),
                "check_out": str(payload["check_out"]),
                "contact_name": payload["contact_name"],
                "contact_phone": payload["contact_phone"],
                "guest_market": payload["guest_market"],
                "rooms[0][core_room_type_id]": str(payload["rooms"][0]["core_room_type_id"]),
                "rooms[0][rate_plan_id]": str(payload["rooms"][0]["rate_plan_id"]),
                "rooms[0][quantity]": "1",
                "rooms[0][meal_plan_ids]": "66",
            },
            format="multipart",
        )

        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn("Must be a JSON list", str(response.data["error"]))

    def test_public_booking_accepts_optional_guest_identity_photo_form_data(self):
        payload = self.payload()
        response = self.client.post(
            "/api/v1/public/bookings/",
            {
                "core_business_id": payload["core_business_id"],
                "check_in": str(payload["check_in"]),
                "check_out": str(payload["check_out"]),
                "contact_name": payload["contact_name"],
                "contact_phone": payload["contact_phone"],
                "guest_market": payload["guest_market"],
                "rooms[0][core_room_type_id]": payload["rooms"][0]["core_room_type_id"],
                "rooms[0][rate_plan_id]": payload["rooms"][0]["rate_plan_id"],
                "rooms[0][quantity]": 1,
                "rooms[0][adults]": 2,
                "rooms[0][children]": 0,
                "rooms[1][core_room_type_id]": payload["rooms"][0]["core_room_type_id"],
                "rooms[1][rate_plan_id]": payload["rooms"][0]["rate_plan_id"],
                "rooms[1][quantity]": 1,
                "rooms[1][adults]": 2,
                "rooms[1][children]": 0,
                "guest[0][name]": "Myo Myo",
                "guest[0][nrc_number]": "12/ABC(N)123456",
                "guest[0][identity_type]": "nrc",
                "guest[0][identity_number]": "12/ABC(N)123456",
                "guest[0][is_primary]": "true",
                "guest[0][photo]": SimpleUploadedFile(
                    "myo-myo.jpg", b"identity-image", content_type="image/jpeg"
                ),
                "guest[1][name]": "Su Su",
                "guest[1][is_primary]": "false",
            },
            format="multipart",
        )

        self.assertEqual(response.status_code, 201, response.data)
        booking = Booking.objects.get(id=response.data["data"]["id"])
        self.assertEqual(booking.rooms.count(), 2)
        self.assertEqual(booking.guests.count(), 2)
        primary_guest = booking.guests.get(is_primary=True)
        self.assertEqual(primary_guest.identity_number, "12/ABC(N)123456")
        document = GuestIdentityDocument.objects.get(guest=primary_guest)
        self.assertEqual(document.document_number, "12/ABC(N)123456")
        self.assertFalse(booking.guests.get(name="Su Su").identity_documents.exists())

    @override_settings(DEMO_PAYMENT_ENABLED=True)
    def test_demo_payment_confirms_booking_and_reserves_inventory(self):
        payload = self.payload()
        payload["check_in"] = str(payload["check_in"])
        payload["check_out"] = str(payload["check_out"])
        created = self.client.post("/api/v1/public/bookings/", payload, format="json")
        token = created.data["data"]["public_token"]

        paid = self.client.post(f"/api/v1/public/bookings/{token}/demo-payment/", {}, format="json")
        self.assertEqual(paid.status_code, 201, paid.data)
        self.assertEqual(paid.data["data"]["booking"]["status"], Booking.Status.CONFIRMED)
        self.assertEqual(paid.data["data"]["payment"]["status"], Payment.Status.PAID)
        self.assertEqual(list(DailyInventory.objects.values_list("held_rooms", flat=True)), [0, 0])
        self.assertEqual(list(DailyInventory.objects.values_list("reserved_rooms", flat=True)), [2, 2])

        duplicate = self.client.post(f"/api/v1/public/bookings/{token}/demo-payment/", {}, format="json")
        self.assertEqual(duplicate.status_code, 200)
        self.assertTrue(duplicate.data["duplicate"])

    @override_settings(DEMO_PAYMENT_ENABLED=False)
    def test_demo_payment_is_hidden_when_disabled(self):
        response = self.client.post(f"/api/v1/public/bookings/{uuid.uuid4()}/demo-payment/", {}, format="json")
        self.assertEqual(response.status_code, 404)

    @override_settings(CORE_SERVICE_KEY="core-service-key")
    @patch("booking.views.CoreClient.post")
    def test_public_aya_payment_starts_core_checkout(self, core_post):
        core_post.return_value = {
            "checkout_type": "form_post",
            "checkout_url": "https://core.test/subscriptions/billing/aya/checkout/AYA-BKG-1/",
        }
        payload = self.payload()
        payload["check_in"] = str(payload["check_in"])
        payload["check_out"] = str(payload["check_out"])
        created = self.client.post("/api/v1/public/bookings/", payload, format="json")
        token = created.data["data"]["public_token"]

        response = self.client.post(f"/api/v1/public/bookings/{token}/aya-payment/", {"channel": "MMQR", "method": "QR"}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["data"]["booking"]["status"], Booking.Status.WAITING_PAYMENT)
        self.assertEqual(response.data["data"]["checkout"]["checkout_type"], "form_post")
        core_post.assert_called_once()
        self.assertEqual(core_post.call_args.args[0], "direct-booking/hotel-bookings/aya-checkout/")
        self.assertEqual(core_post.call_args.args[1]["amount"], 320000)

    def test_core_payment_success_confirms_booking_and_is_idempotent(self):
        payload = self.payload()
        payload["check_in"] = str(payload["check_in"])
        payload["check_out"] = str(payload["check_out"])
        created = self.client.post("/api/v1/public/bookings/", payload, format="json")
        booking_id = created.data["data"]["id"]
        public_token = created.data["data"]["public_token"]

        core_payload = {
            "booking_id": booking_id,
            "booking_public_token": public_token,
            "business_id": self.hotel.core_business_id,
            "payment": {
                "provider": "aya",
                "status": "success",
                "amount": "320000",
                "currency": "MMK",
                "payment_reference": "AYA-BKG-test-001",
                "transaction_id": "AYA-TXN-001",
            },
            "aya": {"status_code": "00", "transaction_id": "AYA-TXN-001"},
        }
        response = self.client.post(
            "/api/v1/admin/payments/core-success/",
            core_payload,
            format="json",
            HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
        )
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["data"]["booking"]["status"], Booking.Status.CONFIRMED)
        self.assertEqual(response.data["data"]["payment"]["provider"], Payment.Provider.AYA)

        duplicate = self.client.post(
            "/api/v1/admin/payments/core-success/",
            core_payload,
            format="json",
            HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
        )
        self.assertEqual(duplicate.status_code, 200, duplicate.data)
        self.assertTrue(duplicate.data["duplicate"])
        self.assertEqual(Payment.objects.filter(provider_reference="AYA-BKG-test-001").count(), 1)

    def test_core_payment_reconciliation_reserves_expired_booking_inventory_once(self):
        from booking.services import expire_pending_bookings

        booking, _ = create_booking(self.payload())
        Booking.objects.filter(pk=booking.pk).update(hold_expires_at=timezone.now() - timedelta(seconds=1))
        expire_pending_bookings()
        booking.refresh_from_db()
        self.assertEqual(booking.status, Booking.Status.EXPIRED)
        self.assertEqual(list(DailyInventory.objects.values_list("held_rooms", flat=True)), [0, 0])

        payload = {
            "booking_id": str(booking.id),
            "business_id": self.hotel.core_business_id,
            "reconcile": True,
            "payment": {
                "amount": str(booking.grand_total), "currency": booking.currency,
                "payment_reference": "AYA-BKG-reconcile",
            },
        }
        url = "/api/v1/admin/payments/core-success/"
        headers = {"HTTP_X_BOOKING_ADMIN_KEY": "test-admin-key"}

        DailyInventory.objects.update(stop_sell=True)
        unavailable = self.client.post(url, payload, format="json", **headers)
        self.assertEqual(unavailable.status_code, 400, unavailable.data)
        booking.refresh_from_db()
        self.assertEqual(booking.status, Booking.Status.EXPIRED)
        self.assertFalse(booking.payments.exists())

        DailyInventory.objects.update(stop_sell=False)
        confirmed = self.client.post(url, payload, format="json", **headers)
        self.assertEqual(confirmed.status_code, 201, confirmed.data)
        self.assertEqual(confirmed.data["data"]["booking"]["status"], Booking.Status.CONFIRMED)
        duplicate = self.client.post(url, payload, format="json", **headers)
        self.assertEqual(duplicate.status_code, 200, duplicate.data)
        self.assertEqual(booking.payments.count(), 1)
        self.assertEqual(list(DailyInventory.objects.values_list("reserved_rooms", flat=True)), [2, 2])

    def test_admin_api_requires_key(self):
        denied = self.client.get("/api/v1/admin/bookings/")
        allowed = self.client.get("/api/v1/admin/bookings/", HTTP_X_BOOKING_ADMIN_KEY="test-admin-key")
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(allowed.status_code, 200)

    @override_settings(BOOKING_REQUIRE_BUSINESS_SCOPE=True)
    def test_production_admin_api_requires_business_scope(self):
        denied = self.client.get(
            "/api/v1/admin/rate-plans/",
            HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
        )
        allowed = self.client.get(
            "/api/v1/admin/rate-plans/",
            HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
            HTTP_X_BOOKING_BUSINESS_ID=str(self.hotel.core_business_id),
        )
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(allowed.status_code, 200)

    def test_business_scope_filters_and_rejects_cross_hotel_write(self):
        other_hotel = Hotel.objects.create(core_business_id=88, name="Other Hotel")
        other_room_type = RoomType.objects.create(
            hotel=other_hotel,
            core_room_type_id=401,
            name="Other Room",
            max_adults=2,
            max_occupancy=2,
        )
        RatePlan.objects.create(
            room_type=other_room_type,
            code="other-local",
            name="Other Local",
            guest_market="local",
            default_price=Decimal("50000"),
        )
        headers = {
            "HTTP_X_BOOKING_ADMIN_KEY": "test-admin-key",
            "HTTP_X_BOOKING_BUSINESS_ID": str(self.hotel.core_business_id),
        }
        listed = self.client.get("/api/v1/admin/rate-plans/", **headers)
        self.assertEqual(listed.status_code, 200)
        self.assertEqual({row["room_type"] for row in listed.data["data"]}, {self.room_type.id})

        cross_write = self.client.post(
            "/api/v1/admin/rate-plans/",
            {
                "room_type": other_room_type.id,
                "code": "forbidden-plan",
                "name": "Forbidden",
                "guest_market": "local",
                "currency": "MMK",
                "default_price": "10000.00",
            },
            format="json",
            **headers,
        )
        self.assertEqual(cross_write.status_code, 400)

    def test_bulk_inventory_upsert_and_committed_room_guard(self):
        headers = {
            "HTTP_X_BOOKING_ADMIN_KEY": "test-admin-key",
            "HTTP_X_BOOKING_BUSINESS_ID": str(self.hotel.core_business_id),
        }
        payload = {
            "room_type_id": self.room_type.id,
            "start_date": str(self.check_in),
            "end_date": str(self.check_in + timedelta(days=2)),
            "total_rooms": 10,
            "stop_sell": False,
        }
        created = self.client.post(
            "/api/v1/admin/inventory/bulk-upsert/",
            payload,
            format="json",
            **headers,
        )
        self.assertEqual(created.status_code, 200, created.data)
        self.assertEqual(created.data["data"]["created"], 3)
        self.assertEqual(DailyInventory.objects.filter(room_type=self.room_type, total_rooms=10).count(), 3)

        first = DailyInventory.objects.get(room_type=self.room_type, stay_date=self.check_in)
        first.reserved_rooms = 2
        first.save(update_fields=["reserved_rooms"])
        payload["total_rooms"] = 1
        rejected = self.client.post(
            "/api/v1/admin/inventory/bulk-upsert/",
            payload,
            format="json",
            **headers,
        )
        self.assertEqual(rejected.status_code, 400)
        first.refresh_from_db()
        self.assertEqual(first.total_rooms, 10)

    def test_room_board_aggregates_reserved_oos_and_unassigned_rooms(self):
        self.room_type.core_snapshot = {
            "photos": [
                {"id": 11, "image": "https://media.example/room.jpg", "is_cover": True},
            ],
            "beds": [
                {"bed_type": {"id": 7, "name": "King Bed"}, "quantity": 1},
            ],
            "room_area": 301,
            "room_area_from": 300,
            "room_area_to": 320,
            "area_unit": "sqft",
            "size_sqft": 301,
            "extra_bed_quantity": 2,
        }
        self.room_type.save(update_fields=["core_snapshot"])
        room_801 = PhysicalRoom.objects.create(
            hotel=self.hotel,
            room_type=self.room_type,
            core_physical_room_id=801,
            core_building_id=7001,
            core_floor_id=8008,
            room_number="801",
            building="Main Building",
            floor="8",
            core_snapshot={
                "room_type": {
                    "room_standard": {"id": 4, "name": "Deluxe"},
                },
                "room_view": {"id": 3, "name": "City View"},
                "beds": [{"bed_type": {"id": 9, "name": "Physical King Bed"}, "quantity": 1}],
                "room_area": 315,
                "area_unit": "sqft",
                "extra_bed_available": True,
                "extra_bed_quantity": 1,
            },
        )
        PhysicalRoom.objects.create(
            hotel=self.hotel,
            room_type=self.room_type,
            core_physical_room_id=802,
            core_building_id=7001,
            core_floor_id=8008,
            room_number="802",
            building="Main Building",
            floor="8",
            status=PhysicalRoom.Status.OUT_OF_SERVICE,
            note="Air conditioner repair",
        )
        room_803 = PhysicalRoom.objects.create(
            hotel=self.hotel,
            room_type=self.room_type,
            core_physical_room_id=803,
            core_building_id=7001,
            core_floor_id=8008,
            room_number="803",
            building="Main Building",
            floor="8",
        )
        payload = self.payload()
        payload["rooms"][0]["quantity"] = 1
        payload["rooms"][0]["adults"] = 2
        booking, _ = create_booking(payload)
        record_payment(booking, {"provider": "cash", "amount": booking.grand_total, "status": Payment.Status.PAID})
        booking.refresh_from_db()
        future_payload = self.payload()
        future_payload["check_in"] = self.check_in + timedelta(days=2)
        future_payload["check_out"] = self.check_in + timedelta(days=3)
        future_payload["guest_market"] = RatePlan.GuestMarket.FOREIGN
        future_payload["rooms"][0]["quantity"] = 1
        future_payload["rooms"][0]["adults"] = 2
        future_booking, _ = create_booking(future_payload)
        record_payment(future_booking, {"provider": "cash", "amount": future_booking.grand_total, "status": Payment.Status.PAID})
        future_booking.refresh_from_db()
        RoomAssignment.objects.filter(booking_room__booking=future_booking).delete()
        RoomAssignment.objects.create(booking_room=future_booking.rooms.get(), physical_room=room_803)
        ensure_daily_inventory_for_room_type(
            self.room_type, start_date=self.check_in + timedelta(days=3), days=1,
        )
        later_payload = self.payload()
        later_payload["check_in"] = self.check_in + timedelta(days=3)
        later_payload["check_out"] = self.check_in + timedelta(days=4)
        later_payload["rooms"][0]["quantity"] = 1
        later_payload["rooms"][0]["adults"] = 2
        later_booking, _ = create_booking(later_payload)
        record_payment(later_booking, {
            "provider": "cash", "amount": later_booking.grand_total, "status": Payment.Status.PAID,
        })
        RoomAssignment.objects.filter(booking_room__booking=later_booking).delete()
        RoomAssignment.objects.create(booking_room=later_booking.rooms.get(), physical_room=room_803)
        headers = {
            "HTTP_X_BOOKING_ADMIN_KEY": "test-admin-key",
            "HTTP_X_BOOKING_BUSINESS_ID": str(self.hotel.core_business_id),
        }
        board = self.client.get(
            "/api/v1/admin/room-board/",
            {"date": str(self.check_in), "building_id": 7001},
            **headers,
        )
        self.assertEqual(board.status_code, 200, board.data)
        summary = board.data["data"]["summary"]
        self.assertEqual(summary["reserved"], 1)
        self.assertEqual(summary["out_of_service"], 1)
        self.assertEqual(summary["unassigned_bookings"], 0)
        self.assertEqual(board.data["data"]["floors"][0]["building_id"], 7001)
        self.assertEqual(board.data["data"]["floors"][0]["floor_id"], 8008)
        reserved = next(room for room in board.data["data"]["rooms"] if room["display_status"] == "reserved")
        self.assertEqual(reserved["building_id"], 7001)
        self.assertEqual(reserved["floor_id"], 8008)
        self.assertEqual(reserved["room_view"], {"id": 3, "name": "City View"})
        self.assertEqual(reserved["room_standard"], {"id": 4, "name": "Deluxe"})
        self.assertEqual(reserved["room_standard_id"], 4)
        self.assertEqual(reserved["view"], reserved["room_view"])
        self.assertEqual(reserved["bed_type"], {"id": 9, "name": "Physical King Bed"})
        self.assertEqual(reserved["beds"][0]["quantity"], 1)
        self.assertEqual(reserved["room_area"], 315)
        self.assertEqual(reserved["area_unit"], "sqft")
        self.assertEqual(reserved["size_sqft"], 315)
        self.assertTrue(reserved["extra_bed_available"])
        self.assertEqual(reserved["extra_bed_quantity"], 1)
        self.assertEqual(reserved["room_type"]["name"], self.room_type.name)
        self.assertEqual(reserved["room_type"]["room_type_name"], self.room_type.name)
        self.assertEqual(reserved["room_type"]["photos"][0]["id"], 11)
        self.assertEqual(reserved["room_type"]["bed_type"], {"id": 7, "name": "King Bed"})
        self.assertEqual(reserved["room_type"]["bed_types"], [{"id": 7, "name": "King Bed"}])
        self.assertEqual(reserved["room_type"]["room_area"], 301)
        self.assertEqual(reserved["room_type"]["area_unit"], "sqft")
        self.assertEqual(reserved["room_type"]["extra_bed_quantity"], 2)
        self.assertEqual(reserved["room_type"]["breakfast"], {
            "type": "no_breakfast",
            "included": False,
            "selectable": False,
            "meal_plan": None,
            "price": None,
        })
        self.assertEqual(reserved["room_type"]["price"]["base_price"], Decimal("80000"))
        self.assertEqual(reserved["room_type"]["price"]["currency"], "MMK")
        self.assertEqual(reserved["assignment"]["booking_reference"], booking.reference)
        self.assertEqual(reserved["assignment"]["source"], booking.source)
        self.assertEqual(reserved["current_booking"]["source"], booking.source)
        self.assertEqual(reserved["assignment"]["payment_status"], "paid")
        self.assertEqual(reserved["timeline"]["text"], "Reserved: 2 Nights")
        out_of_service = next(
            room for room in board.data["data"]["rooms"] if room["display_status"] == "out_of_service"
        )
        self.assertEqual(out_of_service["status_note"], "Air conditioner repair")
        self.assertEqual(out_of_service["oos_note"], "Air conditioner repair")
        self.assertIsNone(reserved["oos_note"])
        available_with_next = next(room for room in board.data["data"]["rooms"] if room["room_number"] == "803")
        self.assertEqual(available_with_next["display_status"], "available")
        self.assertEqual(available_with_next["timeline"]["text"], "Vacant: 2 Days | Reserved: 1 Night")
        self.assertEqual(available_with_next["timeline"]["next_reserved"]["booking_reference"], future_booking.reference)
        self.assertEqual(
            [item["booking_reference"] for item in available_with_next["next_reservations"]],
            [future_booking.reference, later_booking.reference],
        )
        self.assertEqual(
            available_with_next["timeline"]["next_reservations"],
            available_with_next["next_reservations"],
        )
        next_reservation = available_with_next["next_reservations"][0]
        self.assertEqual(next_reservation["source"], future_booking.source)
        self.assertEqual(next_reservation["guest_market"], RatePlan.GuestMarket.FOREIGN)
        self.assertEqual(next_reservation["check_in"], future_booking.check_in)
        self.assertEqual(next_reservation["check_out"], future_booking.check_out)
        self.assertEqual(next_reservation["nights"], 1)
        self.assertEqual(next_reservation["adults"], 2)
        self.assertEqual(next_reservation["children"], 0)
        self.assertEqual(next_reservation["guest_name"], future_booking.contact_name)
        self.assertEqual(next_reservation["guest_phone"], future_booking.contact_phone)
        self.assertEqual(next_reservation["currency"], "MMK")
        self.assertEqual(next_reservation["nightly_price"], Decimal("80000"))
        self.assertEqual(next_reservation["grand_total"], Decimal("80000"))
        self.assertEqual(next_reservation["formatted_grand_total"], "MMK 80,000")
        self.assertEqual(next_reservation["payment_status"], "paid")
        self.assertEqual(next_reservation["invoice_count"], 1)
        self.assertEqual(next_reservation["receipt_count"], 1)
        self.assertEqual(next_reservation["total_rooms"], 1)

    def test_physical_room_detail_includes_current_booking(self):
        room = PhysicalRoom.objects.create(
            hotel=self.hotel,
            room_type=self.room_type,
            core_physical_room_id=901,
            room_number="303",
            building="Main Building",
            floor="3",
            core_snapshot={
                "room_type": {
                    "room_standard": {"id": 5, "name": "Superior"},
                },
                "room_view": {"name": "City View"},
                "room_views": [
                    {"id": 1, "name": "City View"},
                    {"id": 2, "name": "Garden View"},
                ],
                "bath_type": {"id": 3, "name": "Shower"},
                "bath_types": [
                    {"id": 3, "name": "Shower"},
                    {"id": 4, "name": "Bathtub"},
                ],
                "beds": [{"bed_type": {"id": 1, "name": "King Bed"}, "quantity": 1}],
                "room_area": 301,
                "area_unit": "sqft",
            },
        )
        payload = self.payload()
        payload["rooms"][0]["quantity"] = 1
        payload["rooms"][0]["adults"] = 2
        payload["rooms"][0]["children"] = 1
        booking, _ = create_booking(payload)
        record_payment(booking, {"provider": "cash", "amount": booking.grand_total, "status": Payment.Status.PAID})
        headers = {
            "HTTP_X_BOOKING_ADMIN_KEY": "test-admin-key",
            "HTTP_X_BOOKING_BUSINESS_ID": str(self.hotel.core_business_id),
        }

        response = self.client.get(
            f"/api/v1/admin/physical-rooms/{room.id}/",
            {"date": str(self.check_in)},
            **headers,
        )

        self.assertEqual(response.status_code, 200, response.data)
        data = response.data["data"]
        self.assertEqual(data["room_number"], "303")
        self.assertEqual(data["room_view"], {"name": "City View"})
        self.assertEqual(len(data["room_views"]), 2)
        self.assertEqual(data["bath_type"], {"id": 3, "name": "Shower"})
        self.assertEqual(len(data["bath_types"]), 2)
        self.assertEqual(data["room_standard"], {"id": 5, "name": "Superior"})
        self.assertEqual(data["room_standard_id"], 5)
        self.assertEqual(data["bed_type"], {"id": 1, "name": "King Bed"})
        self.assertEqual(data["room_area"], 301)
        self.assertEqual(data["size_sqft"], 301)
        self.assertEqual(data["display_status"], "reserved")
        self.assertEqual(data["room_type"]["name"], self.room_type.name)
        self.assertEqual(data["current_booking"]["reference"], booking.reference)
        self.assertEqual(data["current_booking"]["source"], booking.source)
        self.assertEqual(data["current_booking"]["payment_status"], "paid")
        self.assertEqual(data["current_booking"]["guest_count"], {"adults": 2, "children": 1, "total": 3})
        self.assertEqual(data["current_booking"]["amount"]["grand_total"], booking.grand_total)
        invoice_data = data["current_booking"]["invoices"]
        self.assertEqual({item["id"] for item in invoice_data},
                         {str(invoice.pk) for invoice in booking.invoices.all()})
        self.assertTrue(invoice_data)
        self.assertIn("lines", invoice_data[0])
        self.assertIn("charge_groups", invoice_data[0])
        self.assertIn("balance", invoice_data[0])
        self.assertIn("invoice_pdf_url", invoice_data[0])

        guest_data = data["current_booking"]["primary_guest"]
        self.assertIn("nrc_number", guest_data)
        self.assertIn("passport_number", guest_data)
        self.assertIn("identity_type", guest_data)
        self.assertIn("identity_number", guest_data)
        self.assertIn("is_primary", guest_data)
        self.assertIn("documents", guest_data)

    def test_room_board_keeps_overdue_checked_in_booking_as_current_across_mode_change(self):
        room = PhysicalRoom.objects.create(
            hotel=self.hotel,
            room_type=self.room_type,
            room_number="OVERDUE-1",
            status=PhysicalRoom.Status.OCCUPIED,
        )
        booking, _ = create_booking(self.payload())
        booking.status = Booking.Status.CHECKED_IN
        booking.inventory_mode = Hotel.InventoryMode.ROOM_TYPE_COUNT
        booking.check_in = timezone.localdate() - timedelta(days=6)
        booking.check_out = timezone.localdate() - timedelta(days=5)
        booking.save(update_fields=[
            "status", "inventory_mode", "check_in", "check_out", "updated_at",
        ])
        assignment = RoomAssignment.objects.create(
            booking_room=booking.rooms.first(),
            physical_room=room,
        )
        headers = {
            "HTTP_X_BOOKING_ADMIN_KEY": "test-admin-key",
            "HTTP_X_BOOKING_BUSINESS_ID": str(self.hotel.core_business_id),
        }

        response = self.client.get(
            "/api/v1/admin/room-board/",
            {"date": str(timezone.localdate())},
            **headers,
        )

        self.assertEqual(response.status_code, 200, response.data)
        board_room = next(
            item for item in response.data["data"]["rooms"] if item["id"] == room.id
        )
        self.assertEqual(board_room["display_status"], "occupied")
        self.assertEqual(str(board_room["current_booking"]["id"]), str(booking.id))

        checkout = self.client.post(
            f"/api/v1/admin/bookings/{booking.id}/check-out-room/",
            {"assignment_id": assignment.id},
            format="json",
            **headers,
        )
        self.assertEqual(checkout.status_code, 200, checkout.data)
        booking.refresh_from_db()
        assignment.refresh_from_db()
        self.assertEqual(booking.status, Booking.Status.CHECKED_OUT)
        self.assertIsNotNone(assignment.released_at)

    def test_count_inventory_booking_cannot_enter_physical_room_pms_workflow(self):
        room = PhysicalRoom.objects.create(
            hotel=self.hotel,
            room_type=self.room_type,
            room_number="COUNT-MODE-1",
        )
        booking, _ = create_booking(self.payload())
        booking.inventory_mode = Hotel.InventoryMode.ROOM_TYPE_COUNT
        booking.status = Booking.Status.CONFIRMED
        booking.hold_expires_at = None
        booking.save(update_fields=[
            "inventory_mode", "status", "hold_expires_at", "updated_at",
        ])
        headers = {
            "HTTP_X_BOOKING_ADMIN_KEY": "test-admin-key",
            "HTTP_X_BOOKING_BUSINESS_ID": str(self.hotel.core_business_id),
        }

        response = self.client.post(
            f"/api/v1/admin/bookings/{booking.id}/assign-room/",
            {
                "booking_room_id": booking.rooms.first().id,
                "physical_room_id": room.id,
            },
            format="json",
            **headers,
        )

        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn("physical_room inventory mode", str(response.data))
        self.assertFalse(RoomAssignment.objects.filter(physical_room=room).exists())

    def test_pms_booking_uses_physical_inventory_when_ota_uses_room_counts(self):
        self.hotel.inventory_mode = Hotel.InventoryMode.ROOM_TYPE_COUNT
        self.hotel.save(update_fields=["inventory_mode"])
        payload = self.payload()
        payload["source"] = Booking.Source.PMS

        booking, _ = create_booking(payload)

        self.assertEqual(booking.source, Booking.Source.PMS)
        self.assertEqual(booking.inventory_mode, Hotel.InventoryMode.PHYSICAL_ROOM)

    def test_assignment_requires_confirmed_booking_and_vacant_room(self):
        room = PhysicalRoom.objects.create(
            hotel=self.hotel,
            room_type=self.room_type,
            room_number="801",
            status=PhysicalRoom.Status.OUT_OF_SERVICE,
        )
        booking, _ = create_booking(self.payload())
        headers = {
            "HTTP_X_BOOKING_ADMIN_KEY": "test-admin-key",
            "HTTP_X_BOOKING_BUSINESS_ID": str(self.hotel.core_business_id),
        }
        pending = self.client.post(
            f"/api/v1/admin/bookings/{booking.id}/assign-room/",
            {"booking_room_id": booking.rooms.get().id, "physical_room_id": room.id},
            format="json",
            **headers,
        )
        self.assertEqual(pending.status_code, 400)
        record_payment(booking, {"provider": "cash", "amount": booking.grand_total, "status": Payment.Status.PAID})
        not_vacant = self.client.post(
            f"/api/v1/admin/bookings/{booking.id}/assign-room/",
            {"booking_room_id": booking.rooms.get().id, "physical_room_id": room.id},
            format="json",
            **headers,
        )
        self.assertEqual(not_vacant.status_code, 400)

    def test_cancel_confirmed_booking_releases_room_assignment(self):
        room = PhysicalRoom.objects.create(
            hotel=self.hotel,
            room_type=self.room_type,
            room_number="801",
        )
        booking, _ = create_booking(self.payload())
        record_payment(booking, {"provider": "cash", "amount": booking.grand_total, "status": Payment.Status.PAID})
        booking.refresh_from_db()
        assignment = RoomAssignment.objects.create(booking_room=booking.rooms.get(), physical_room=room)
        canceled = cancel_booking(booking)
        assignment.refresh_from_db()
        self.assertEqual(canceled.status, Booking.Status.CANCELED)
        self.assertIsNotNone(assignment.released_at)

    @override_settings(BOOKING_ADMIN_API_KEY="test-admin-key")
    @patch("booking.views.create_and_queue_ota_booking_notification")
    def test_cancel_ota_booking_does_not_send_notification(self, queue_notification):
        payload = self.payload()
        payload["source"] = Booking.Source.OTA
        booking, _ = create_booking(payload)
        record_payment(
            booking,
            {
                "provider": "cash",
                "amount": booking.grand_total,
                "status": Payment.Status.PAID,
            },
        )

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                f"/api/v1/admin/bookings/{booking.id}/cancel/",
                format="json",
                HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
                HTTP_X_BOOKING_BUSINESS_ID=str(self.hotel.core_business_id),
            )

        self.assertEqual(response.status_code, 200, response.data)
        booking.refresh_from_db()
        self.assertEqual(booking.status, Booking.Status.CANCELED)
        queue_notification.assert_not_called()
        self.assertFalse(
            OTABookingNotification.objects.filter(
                booking=booking,
                event_type=OTABookingNotification.EventType.CANCELLED,
            ).exists()
        )

    def test_integration_status_reports_synced_catalog_counts(self):
        PhysicalRoom.objects.create(hotel=self.hotel, room_type=self.room_type, room_number="801")
        response = self.client.get(
            "/api/v1/admin/integration-status/",
            HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
            HTTP_X_BOOKING_BUSINESS_ID=str(self.hotel.core_business_id),
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["data"]["status"], "active")
        self.assertEqual(response.data["data"]["counts"]["room_types"], 1)
        self.assertEqual(response.data["data"]["counts"]["physical_rooms"], 1)

    def test_admin_can_create_update_and_deactivate_custom_rate_plan(self):
        headers = {"HTTP_X_BOOKING_ADMIN_KEY": "test-admin-key"}
        created = self.client.post(
            "/api/v1/admin/rate-plans/",
            {
                "room_type": self.room_type.id,
                "code": "local-no-refund",
                "name": "Local No Refund",
                "guest_market": "local",
                "currency": "MMK",
                "default_price": "70000.00",
                "extra_bed_price": "20000.00",
                "breakfast_included": False,
                "refundable": False,
                "cancellation_policy": {"type": "non_refundable"},
                "is_active": True,
            },
            format="json",
            **headers,
        )
        self.assertEqual(created.status_code, 201, created.data)
        created_data = created.data["data"]
        self.assertEqual(created_data["source"], RatePlan.Source.BOOKING)
        self.assertFalse(created_data["is_default"])

        updated = self.client.patch(
            f"/api/v1/admin/rate-plans/{created_data['id']}/",
            {"default_price": "75000.00"},
            format="json",
            **headers,
        )
        self.assertEqual(updated.status_code, 200, updated.data)
        self.assertEqual(updated.data["data"]["default_price"], 75000.0)

        deleted = self.client.delete(
            f"/api/v1/admin/rate-plans/{created_data['id']}/",
            **headers,
        )
        self.assertEqual(deleted.status_code, 204)
        custom = RatePlan.objects.get(id=created_data["id"])
        self.assertFalse(custom.is_active)

    def test_core_generated_rate_plan_is_read_only(self):
        core_plan = RatePlan.objects.create(
            room_type=self.room_type,
            core_rate_plan_id="room-301-core-default",
            source=RatePlan.Source.CORE,
            is_default=True,
            code="core-default",
            name="Core Default",
            guest_market="local",
            currency="MMK",
            default_price=Decimal("80000"),
        )
        headers = {"HTTP_X_BOOKING_ADMIN_KEY": "test-admin-key"}
        updated = self.client.patch(
            f"/api/v1/admin/rate-plans/{core_plan.id}/",
            {"default_price": "90000.00"},
            format="json",
            **headers,
        )
        deleted = self.client.delete(
            f"/api/v1/admin/rate-plans/{core_plan.id}/",
            **headers,
        )
        self.assertEqual(updated.status_code, 400)
        self.assertEqual(deleted.status_code, 400)

    def test_bulk_upsert_daily_rates_for_inclusive_date_range(self):
        start_date = self.check_in
        end_date = self.check_in + timedelta(days=2)
        payload = {
            "rate_plan_id": self.rate_plan.id,
            "start_date": str(start_date),
            "end_date": str(end_date),
            "price": "120000.00",
            "min_stay": 2,
            "closed_to_arrival": False,
            "closed_to_departure": False,
        }
        created = self.client.post(
            "/api/v1/admin/rates/bulk-upsert/",
            payload,
            format="json",
            HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
        )
        self.assertEqual(created.status_code, 200, created.data)
        self.assertEqual(created.data["data"]["created"], 3)
        self.assertEqual(created.data["data"]["updated"], 0)

        payload["price"] = "150000.00"
        updated = self.client.post(
            "/api/v1/admin/rates/bulk-upsert/",
            payload,
            format="json",
            HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
        )
        self.assertEqual(updated.data["data"]["created"], 0)
        self.assertEqual(updated.data["data"]["updated"], 3)
        self.assertEqual(
            DailyRate.objects.filter(rate_plan=self.rate_plan, price=Decimal("150000.00")).count(),
            3,
        )

    def test_rate_period_api_rejects_overlapping_active_periods(self):
        headers = {"HTTP_X_BOOKING_ADMIN_KEY": "test-admin-key"}
        first = self.client.post(
            "/api/v1/admin/rate-periods/",
            {
                "rate_plan": self.rate_plan.id,
                "name": "High Season",
                "start_date": str(self.check_in),
                "end_date": str(self.check_out + timedelta(days=10)),
                "price": "120000.00",
            },
            format="json",
            **headers,
        )
        self.assertEqual(first.status_code, 201, first.data)
        overlap = self.client.post(
            "/api/v1/admin/rate-periods/",
            {
                "rate_plan": self.rate_plan.id,
                "name": "Overlapping Season",
                "start_date": str(self.check_in + timedelta(days=1)),
                "end_date": str(self.check_out + timedelta(days=20)),
                "price": "140000.00",
            },
            format="json",
            **headers,
        )
        self.assertEqual(overlap.status_code, 400)

    def test_daily_rate_requires_price(self):
        response = self.client.post(
            "/api/v1/admin/rates/",
            {
                "rate_plan": self.rate_plan.id,
                "stay_date": str(self.check_in),
            },
            format="json",
            HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
        )
        self.assertEqual(response.status_code, 400)
        self.assertTrue(any(item.startswith("Price -") for item in response.data["error"]))

    @patch("booking.views.sync_business_from_core")
    def test_core_activation_event_is_idempotent(self, sync_business):
        sync_business.return_value = {"hotel_id": self.hotel.id}
        event_id = uuid.uuid4()
        payload = {"event_id": str(event_id), "event_type": "direct_booking.activated", "business_id": 77}
        first = self.client.post("/api/v1/admin/core-events/", payload, format="json", HTTP_X_BOOKING_ADMIN_KEY="test-admin-key")
        second = self.client.post("/api/v1/admin/core-events/", payload, format="json", HTTP_X_BOOKING_ADMIN_KEY="test-admin-key")
        self.assertEqual(first.status_code, 200)
        self.assertTrue(second.data["duplicate"])
        sync_business.assert_called_once_with(77)
        self.assertTrue(CoreIntegrationEvent.objects.filter(event_id=event_id).exists())

    @patch("booking.views.sync_business_from_core")
    def test_failed_core_event_sync_rolls_back_event_claim_for_retry(self, sync_business):
        sync_business.side_effect = CoreIntegrationError("Temporary Core failure")
        event_id = uuid.uuid4()
        payload = {
            "event_id": str(event_id),
            "event_type": "direct_booking.catalog_changed",
            "business_id": 77,
        }

        response = self.client.post(
            "/api/v1/admin/core-events/",
            payload,
            format="json",
            HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
        )

        self.assertEqual(response.status_code, 502)
        self.assertFalse(CoreIntegrationEvent.objects.filter(event_id=event_id).exists())

    def test_core_revoke_event_deprovisions_hotel(self):
        payload = {"event_id": str(uuid.uuid4()), "event_type": "direct_booking.revoked", "business_id": 77}
        response = self.client.post("/api/v1/admin/core-events/", payload, format="json", HTTP_X_BOOKING_ADMIN_KEY="test-admin-key")
        self.assertEqual(response.status_code, 200)
        self.hotel.refresh_from_db()
        self.room_type.refresh_from_db()
        self.assertFalse(self.hotel.is_active)
        self.assertFalse(self.room_type.booking_enabled)


    def test_pms_available_room_search_groups_same_type_price_first_and_excludes_selected_conflicts(self):
        self.hotel.package = Hotel.Package.PMS
        self.hotel.save(update_fields=["package"])
        self.room_type.core_snapshot = {
            **(self.room_type.core_snapshot or {}),
            "room_standard": {"id": 13, "name": "Double Room"},
        }
        self.room_type.save(update_fields=["core_snapshot"])
        current = PhysicalRoom.objects.create(
            hotel=self.hotel, room_type=self.room_type, room_number="101", status=PhysicalRoom.Status.OCCUPIED,
        )
        same_type = PhysicalRoom.objects.create(
            hotel=self.hotel, room_type=self.room_type, room_number="102",
            core_snapshot={
                "room_view": {"id": 1, "name": "City"},
                "room_area": 300,
                "area_unit": "sqft",
                "extra_bed_available": True,
                "extra_bed_quantity": 2,
            },
        )
        selected = PhysicalRoom.objects.create(
            hotel=self.hotel, room_type=self.room_type, room_number="103",
        )
        conflicting = PhysicalRoom.objects.create(
            hotel=self.hotel, room_type=self.room_type, room_number="104",
        )
        other_type = RoomType.objects.create(
            hotel=self.hotel,
            core_room_type_id=302,
            name="Suite",
            max_adults=4,
            max_children=2,
            max_occupancy=6,
            default_inventory=1,
        )
        other_plan = RatePlan.objects.create(
            room_type=other_type,
            code="suite-local",
            name="Suite Local",
            guest_market=RatePlan.GuestMarket.LOCAL,
            currency="MMK",
            default_price=Decimal("120000"),
            is_default=True,
        )
        other = PhysicalRoom.objects.create(hotel=self.hotel, room_type=other_type, room_number="201")
        conflict_booking = Booking.objects.create(
            reference="PMS-CONFLICT",
            hotel=self.hotel,
            status=Booking.Status.CONFIRMED,
            source=Booking.Source.PMS,
            check_in=self.check_in,
            check_out=self.check_out,
            contact_name="Conflict",
            contact_phone="091111111",
        )
        conflict_booking_room = BookingRoom.objects.create(
            booking=conflict_booking,
            room_type=self.room_type,
            rate_plan=self.rate_plan,
        )
        RoomAssignment.objects.create(booking_room=conflict_booking_room, physical_room=conflicting)
        headers = {
            "HTTP_X_BOOKING_ADMIN_KEY": "test-admin-key",
            "HTTP_X_BOOKING_BUSINESS_ID": str(self.hotel.core_business_id),
        }

        response = self.client.get(
            "/api/v1/admin/available-rooms/search/",
            {
                "check_in": str(self.check_in),
                "check_out": str(self.check_out),
                "adults": 1,
                "children": 0,
                "guest_market": "local",
                "workflow": "reserve",
                "current_room_id": current.id,
                "current_rate_plan_id": self.rate_plan.id,
                "selected_room_ids": f"[{selected.id}]",
            },
            **headers,
        )

        self.assertEqual(response.status_code, 200, response.data)
        groups = response.data["data"]["groups"]
        self.assertEqual(groups[0]["priority"], "same_type_same_price")
        self.assertEqual(groups[0]["room_type"]["id"], self.room_type.id)
        self.assertEqual(groups[0]["room_type"]["breakfast"]["type"], "no_breakfast")
        same_type_payload = next(
            room for group in groups for room in group["rooms"] if room["id"] == same_type.id
        )
        self.assertEqual(same_type_payload["room_standard"], {"id": 13, "name": "Double Room"})
        self.assertEqual(same_type_payload["room_standard_id"], 13)
        self.assertTrue(same_type_payload["extra_bed_available"])
        self.assertEqual(same_type_payload["extra_bed_quantity"], 2)
        returned_ids = {
            room["id"] for group in groups for room in group["rooms"]
        }
        self.assertIn(same_type.id, returned_ids)
        self.assertIn(other.id, returned_ids)
        self.assertNotIn(selected.id, returned_ids)
        self.assertNotIn(conflicting.id, returned_ids)
        self.assertNotIn(current.id, returned_ids)
        self.assertEqual(groups[-1]["rate_plan"]["id"], other_plan.id)

        # Match OTA availability semantics: total occupancy is the capacity
        # constraint; adult/child subtotals do not require exact matching.
        self.room_type.max_adults = 2
        self.room_type.max_children = 2
        self.room_type.max_occupancy = 4
        self.room_type.save(update_fields=["max_adults", "max_children", "max_occupancy"])
        capacity_response = self.client.get(
            "/api/v1/admin/available-rooms/search/",
            {
                "check_in": str(self.check_in),
                "check_out": str(self.check_out),
                "adults": 3,
                "children": 0,
                "guest_market": "local",
                "workflow": "reserve",
                "current_room_id": current.id,
                "current_rate_plan_id": self.rate_plan.id,
                "selected_room_ids": f"[{selected.id}]",
            },
            **headers,
        )
        self.assertEqual(capacity_response.status_code, 200, capacity_response.data)
        capacity_room_ids = {
            room["id"]
            for group in capacity_response.data["data"]["groups"]
            for room in group["rooms"]
        }
        self.assertIn(same_type.id, capacity_room_ids)

    def test_pms_available_room_search_uses_aggregate_room_capacity(self):
        self.hotel.package = Hotel.Package.PMS
        self.hotel.save(update_fields=["package"])
        self.room_type.max_adults = 2
        self.room_type.max_children = 2
        self.room_type.max_occupancy = 2
        self.room_type.save(update_fields=["max_adults", "max_children", "max_occupancy"])
        rooms = [
            PhysicalRoom.objects.create(
                hotel=self.hotel,
                room_type=self.room_type,
                room_number=f"CAP-{index}",
            )
            for index in range(1, 4)
        ]
        headers = {
            "HTTP_X_BOOKING_ADMIN_KEY": "test-admin-key",
            "HTTP_X_BOOKING_BUSINESS_ID": str(self.hotel.core_business_id),
        }
        params = {
            "check_in": str(self.check_in),
            "check_out": str(self.check_out),
            "adults": 6,
            "children": 0,
            "guest_market": "local",
            "workflow": "reserve",
        }

        response = self.client.get(
            "/api/v1/admin/available-rooms/search/", params, **headers,
        )

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["data"]["total_rooms"], 3)
        self.assertEqual(
            {
                room["id"]
                for group in response.data["data"]["groups"]
                for room in group["rooms"]
            },
            {room.id for room in rooms},
        )

        params["adults"] = 7
        insufficient = self.client.get(
            "/api/v1/admin/available-rooms/search/", params, **headers,
        )
        self.assertEqual(insufficient.status_code, 200, insufficient.data)
        self.assertEqual(insufficient.data["data"]["total_rooms"], 0)
        self.assertEqual(insufficient.data["data"]["groups"], [])

    def test_walk_in_v2_creates_one_booking_with_multiple_physical_rooms(self):
        first_room = PhysicalRoom.objects.create(
            hotel=self.hotel, room_type=self.room_type, room_number="W-MULTI-1",
        )
        second_room = PhysicalRoom.objects.create(
            hotel=self.hotel, room_type=self.room_type, room_number="W-MULTI-2",
        )
        headers = {
            "HTTP_X_BOOKING_ADMIN_KEY": "test-admin-key",
            "HTTP_X_BOOKING_BUSINESS_ID": str(self.hotel.core_business_id),
        }
        response = self.client.post(
            "/api/v1/admin/walk-in-booking-v2/",
            {
                "workflow": "direct_check_in",
                "check_in": str(self.check_in),
                "check_out": str(self.check_out),
                "contact_name": "Multi Room Guest",
                "contact_phone": "091111111",
                "guest_market": "local",
                "rooms": [
                    {
                        "physical_room_id": first_room.id,
                        "rate_plan_id": self.rate_plan.id,
                        "adults": 2,
                        "children": 0,
                        "extra_beds": 0,
                    },
                    {
                        "physical_room_id": second_room.id,
                        "rate_plan_id": self.rate_plan.id,
                        "adults": 1,
                        "children": 1,
                        "extra_beds": 0,
                    },
                ],
                "guests": [
                    {"name": "Multi Room Guest", "is_primary": True},
                    {"name": "Second Guest", "is_primary": False},
                ],
                "payment": {
                    "payment_type": "full_payment",
                    "provider": "cash",
                    "status": "paid",
                },
            },
            format="json",
            **headers,
        )

        self.assertEqual(response.status_code, 201, response.data)
        booking = Booking.objects.get(id=response.data["data"]["booking"]["id"])
        self.assertEqual(booking.rooms.count(), 2)
        self.assertEqual(booking.rooms.aggregate(total=Count("assignments"))["total"], 2)
        self.assertEqual(
            set(RoomAssignment.objects.filter(booking_room__booking=booking).values_list("physical_room_id", flat=True)),
            {first_room.id, second_room.id},
        )
        self.assertEqual(booking.grand_total, Decimal("320000"))
        self.assertEqual(booking.amount_paid, booking.grand_total)
        self.assertFalse(PhysicalRoomActionHistory.objects.filter(
            booking=booking,
            action=PhysicalRoomActionHistory.Action.RESERVED,
        ).exists())

    def test_walk_in_v2_accepts_multiple_rooms_in_multipart_form_data(self):
        first_room = PhysicalRoom.objects.create(
            hotel=self.hotel, room_type=self.room_type, room_number="W-FORM-1",
        )
        second_room = PhysicalRoom.objects.create(
            hotel=self.hotel, room_type=self.room_type, room_number="W-FORM-2",
        )
        headers = {
            "HTTP_X_BOOKING_ADMIN_KEY": "test-admin-key",
            "HTTP_X_BOOKING_BUSINESS_ID": str(self.hotel.core_business_id),
        }
        response = self.client.post(
            "/api/v1/admin/walk-in-booking-v2/",
            {
                "workflow": "reservation",
                "check_in": str(self.check_in),
                "check_out": str(self.check_out),
                "contact_name": "Multipart Multi Guest",
                "contact_phone": "092222222",
                "guest_market": "local",
                "rooms[0][physical_room_id]": str(first_room.id),
                "rooms[0][rate_plan_id]": str(self.rate_plan.id),
                "rooms[0][adults]": "1",
                "rooms[0][children]": "0",
                "rooms[1][physical_room_id]": str(second_room.id),
                "rooms[1][rate_plan_id]": str(self.rate_plan.id),
                "rooms[1][adults]": "1",
                "rooms[1][children]": "0",
                "guest[0][name]": "Multipart Multi Guest",
                "guest[0][is_primary]": "true",
            },
            format="multipart",
            **headers,
        )

        self.assertEqual(response.status_code, 201, response.data)
        booking = Booking.objects.get(id=response.data["data"]["booking"]["id"])
        self.assertEqual(booking.rooms.count(), 2)
        self.assertEqual(RoomAssignment.objects.filter(booking_room__booking=booking).count(), 2)
        self.assertEqual(PhysicalRoomActionHistory.objects.filter(
            booking=booking,
            action=PhysicalRoomActionHistory.Action.RESERVED,
        ).count(), 2)

    def test_pms_available_room_search_reserve_allows_non_overlapping_occupied_but_check_in_does_not(self):
        self.hotel.package = Hotel.Package.PMS
        self.hotel.save(update_fields=["package"])
        occupied = PhysicalRoom.objects.create(
            hotel=self.hotel, room_type=self.room_type, room_number="301", status=PhysicalRoom.Status.OCCUPIED,
        )
        headers = {
            "HTTP_X_BOOKING_ADMIN_KEY": "test-admin-key",
            "HTTP_X_BOOKING_BUSINESS_ID": str(self.hotel.core_business_id),
        }
        params = {
            "check_in": str(self.check_in),
            "check_out": str(self.check_out),
            "adults": 1,
            "children": 0,
            "workflow": "reserve",
        }
        reserve = self.client.get("/api/v1/admin/available-rooms/search/", params, **headers)
        self.assertEqual(reserve.status_code, 200, reserve.data)
        self.assertIn(occupied.id, {
            room["id"] for group in reserve.data["data"]["groups"] for room in group["rooms"]
        })

        params["workflow"] = "check_in"
        check_in = self.client.get("/api/v1/admin/available-rooms/search/", params, **headers)
        self.assertEqual(check_in.status_code, 200, check_in.data)
        self.assertNotIn(occupied.id, {
            room["id"] for group in check_in.data["data"]["groups"] for room in group["rooms"]
        })


    def test_superadmin_ota_booking_date_filter_presets(self):
        from datetime import datetime, timezone as dt_timezone
        instant = datetime(2026, 11, 25, 12, 0, tzinfo=dt_timezone.utc)
        zone = timezone.get_current_timezone()
        today = timezone.localdate(instant)
        dates = [today, today - timedelta(days=1), today - timedelta(days=3),
                 today.replace(day=1), today.replace(day=1) - timedelta(days=1)]
        for index, day in enumerate(dates):
            booking = Booking.objects.create(reference=f'PRESET-{index}', hotel=self.hotel,
                source=Booking.Source.OTA, status=Booking.Status.CONFIRMED,
                check_in=self.check_in, check_out=self.check_out,
                contact_name='Guest', contact_phone='0912345', grand_total=1000)
            Booking.objects.filter(pk=booking.pk).update(
                created_at=datetime.combine(day, datetime.min.time().replace(hour=12), tzinfo=zone))
        headers = {'HTTP_AUTHORIZATION': f'Bearer {self.core_access_token()}'}
        for preset, expected in (('all', 5), ('today', 1), ('this_week', 2), ('this_month', 4), ('thismonth', 4)):
            with self.subTest(preset=preset), patch('django.utils.timezone.now', return_value=instant):
                response = self.client.get('/api/v1/superadmin/ota-bookings/',
                    {'date_filter': preset, 'offset': 1, 'limit': 20}, **headers)
                self.assertEqual(response.status_code, 200, response.data)
                self.assertEqual(response.data['data']['total_count'], expected)
        response = self.client.get('/api/v1/superadmin/ota-bookings/', {'date_filter': 'unknown'}, **headers)
        self.assertEqual(response.status_code, 400)

    def test_superadmin_ota_booking_list_groups_dates_and_uses_page_number_offset(self):
        now = timezone.now()
        self.hotel.core_snapshot = {
            "branches": [
                {
                    "id": 2,
                    "is_main": False,
                    "state": {"id": 9, "name": "Other Region"},
                    "city": {"id": 8, "name": "Other City"},
                    "township": {"id": 7, "name": "Other Township"},
                },
                {
                    "id": 1,
                    "is_main": True,
                    "state": {"id": 1, "name": "Mandalay Region"},
                    "city": {"id": 2, "name": "Mandalay"},
                    "township": None,
                },
            ],
        }
        self.hotel.save(update_fields=["core_snapshot"])
        bookings = []
        for index, amount in enumerate((Decimal("10000"), Decimal("20000"), Decimal("30000"))):
            booking = Booking.objects.create(
                reference=f"OTA-MONITOR-{index}",
                hotel=self.hotel,
                source=Booking.Source.OTA,
                status=Booking.Status.CONFIRMED,
                check_in=self.check_in,
                check_out=self.check_out,
                contact_name=f"Guest {index}",
                contact_phone="091111111",
                currency="MMK",
                grand_total=amount,
            )
            Booking.objects.filter(id=booking.id).update(created_at=now - timedelta(days=index))
            bookings.append(booking)
        for index, status_value in enumerate(
            (Booking.Status.CHECKED_IN, Booking.Status.CHECKED_OUT),
            start=3,
        ):
            booking = Booking.objects.create(
                reference=f"OTA-MONITOR-{status_value}",
                hotel=self.hotel,
                source=Booking.Source.OTA,
                status=status_value,
                check_in=self.check_in,
                check_out=self.check_out,
                contact_name=f"{status_value} Guest",
                contact_phone="098888888",
                currency="MMK",
                grand_total=Decimal("40000"),
            )
            Booking.objects.filter(id=booking.id).update(
                created_at=now - timedelta(days=index),
            )
        for status_value in (Booking.Status.PENDING_PAYMENT, Booking.Status.CANCELED):
            Booking.objects.create(
                reference=f"OTA-MONITOR-{status_value}",
                hotel=self.hotel,
                source=Booking.Source.OTA,
                status=status_value,
                check_in=self.check_in,
                check_out=self.check_out,
                contact_name=f"{status_value} Guest",
                contact_phone="099999999",
                currency="MMK",
                grand_total=Decimal("999999"),
            )

        headers = {"HTTP_AUTHORIZATION": f"Bearer {self.core_access_token()}"}
        first = self.client.get(
            "/api/v1/superadmin/ota-bookings/?offset=1&limit=1",
            **headers,
        )
        second = self.client.get(
            "/api/v1/superadmin/ota-bookings/?offset=2&limit=1",
            **headers,
        )

        self.assertEqual(first.status_code, 200, first.data)
        self.assertEqual(first.data["data"]["total_count"], 5)
        self.assertEqual(first.data["data"]["total_pages"], 5)
        self.assertEqual(len(first.data["data"]["results"][0]["bookings"]), 1)
        self.assertIn("created_time", first.data["data"]["results"][0]["bookings"][0])
        self.assertEqual(
            first.data["data"]["results"][0]["bookings"][0]["hotel"]["location"],
            {
                "state": {"id": 1, "name": "Mandalay Region"},
                "city": {"id": 2, "name": "Mandalay"},
                "township": None,
            },
        )
        self.assertEqual(
            str(first.data["data"]["results"][0]["bookings"][0]["id"]),
            str(bookings[0].id),
        )
        self.assertEqual(
            str(second.data["data"]["results"][0]["bookings"][0]["id"]),
            str(bookings[1].id),
        )

    def test_superadmin_ota_views_hide_test_city_unless_explicitly_requested(self):
        normal_booking = Booking.objects.create(
            reference="OTA-NORMAL-CITY",
            hotel=self.hotel,
            source=Booking.Source.OTA,
            status=Booking.Status.CONFIRMED,
            check_in=self.check_in,
            check_out=self.check_out,
            contact_name="Normal City Guest",
            contact_phone="091111111",
            currency="MMK",
            grand_total=Decimal("10000"),
        )
        test_hotel = Hotel.objects.create(
            core_business_id=999998,
            name="Test City Hotel",
            package=Hotel.Package.OTA_PMS,
            core_snapshot={
                "city": {"id": 999999, "name": "Test City"},
            },
        )
        test_booking = Booking.objects.create(
            reference="OTA-TEST-CITY",
            hotel=test_hotel,
            source=Booking.Source.OTA,
            status=Booking.Status.CONFIRMED,
            check_in=self.check_in,
            check_out=self.check_out,
            contact_name="Test City Guest",
            contact_phone="092222222",
            currency="MMK",
            grand_total=Decimal("20000"),
        )
        headers = {"HTTP_AUTHORIZATION": f"Bearer {self.core_access_token()}"}

        booking_list = self.client.get(
            "/api/v1/superadmin/ota-bookings/?offset=1&limit=20",
            **headers,
        )
        self.assertEqual(booking_list.status_code, 200, booking_list.data)
        default_booking_ids = {
            str(booking["id"])
            for group in booking_list.data["data"]["results"]
            for booking in group["bookings"]
        }
        self.assertIn(str(normal_booking.id), default_booking_ids)
        self.assertNotIn(str(test_booking.id), default_booking_ids)

        test_city_list = self.client.get(
            "/api/v1/superadmin/ota-bookings/?city_id=999999&offset=1&limit=20",
            **headers,
        )
        self.assertEqual(test_city_list.status_code, 200, test_city_list.data)
        explicit_booking_ids = {
            str(booking["id"])
            for group in test_city_list.data["data"]["results"]
            for booking in group["bookings"]
        }
        self.assertEqual(explicit_booking_ids, {str(test_booking.id)})

        dashboard = self.client.get(
            "/api/v1/superadmin/ota-booking-dashboard/?offset=1&limit=20",
            **headers,
        )
        self.assertEqual(dashboard.status_code, 200, dashboard.data)
        default_hotel_ids = {
            row["hotel"]["id"] for row in dashboard.data["data"]["results"]
        }
        self.assertIn(self.hotel.id, default_hotel_ids)
        self.assertNotIn(test_hotel.id, default_hotel_ids)

        test_city_dashboard = self.client.get(
            "/api/v1/superadmin/ota-booking-dashboard/?city_id=999999&offset=1&limit=20",
            **headers,
        )
        self.assertEqual(test_city_dashboard.status_code, 200, test_city_dashboard.data)
        explicit_hotel_ids = {
            row["hotel"]["id"]
            for row in test_city_dashboard.data["data"]["results"]
        }
        self.assertEqual(explicit_hotel_ids, {test_hotel.id})

    def test_superadmin_remittances_filter_test_city_with_is_test(self):
        Hotel.objects.create(
            core_business_id=999996,
            name="Zulu Remittance Hotel",
            package=Hotel.Package.OTA_PMS,
        )
        test_hotel = Hotel.objects.create(
            core_business_id=999997,
            name="Remittance Test City Hotel",
            package=Hotel.Package.OTA_PMS,
            core_snapshot={
                "city": {"id": 999999, "name": "Test City"},
            },
        )
        from booking.models import OTARemittance
        for hotel in (self.hotel, test_hotel, Hotel.objects.get(core_business_id=999996)):
            OTARemittance.objects.create(hotel=hotel, period_from=self.check_in, period_to=self.check_out,
                status=OTARemittance.Status.PENDING, net_remittance_amount=1000)
        headers = {"HTTP_AUTHORIZATION": f"Bearer {self.core_access_token()}"}

        default_response = self.client.get(
            "/api/v1/superadmin/remittances/?offset=1&limit=100",
            **headers,
        )
        self.assertEqual(default_response.status_code, 200, default_response.data)
        default_hotel_ids = {
            row["hotel_id"] for row in default_response.data["data"]["results"]
        }
        self.assertIn(self.hotel.id, default_hotel_ids)
        self.assertNotIn(test_hotel.id, default_hotel_ids)
        self.assertFalse(default_response.data["data"]["is_test"])
        default_names = [
            row["hotel_name"] for row in default_response.data["data"]["results"]
        ]
        self.assertEqual(default_names, sorted(default_names, key=str.casefold))
        self.assertEqual(default_response.data["data"]["order_by"], "name_asc")

        descending_response = self.client.get(
            "/api/v1/superadmin/remittances/?order_by=name_desc&offset=1&limit=100",
            **headers,
        )
        self.assertEqual(descending_response.status_code, 200, descending_response.data)
        descending_names = [
            row["hotel_name"] for row in descending_response.data["data"]["results"]
        ]
        self.assertEqual(
            descending_names,
            sorted(descending_names, key=str.casefold, reverse=True),
        )
        self.assertEqual(descending_response.data["data"]["order_by"], "name_desc")

        test_city_response = self.client.get(
            "/api/v1/superadmin/remittances/?is_test=true&offset=1&limit=100",
            **headers,
        )
        self.assertEqual(test_city_response.status_code, 200, test_city_response.data)
        test_city_hotel_ids = {
            row["hotel_id"] for row in test_city_response.data["data"]["results"]
        }
        self.assertEqual(test_city_hotel_ids, {test_hotel.id})
        self.assertTrue(test_city_response.data["data"]["is_test"])

    def test_superadmin_remittance_counts_do_not_follow_result_filters(self):
        Hotel.objects.create(
            core_business_id=999995,
            name="Twice Weekly Count Hotel",
            package=Hotel.Package.OTA_PMS,
            remittance_payout_option=Hotel.RemittancePayoutOption.TWICE_WEEKLY,
        )
        headers = {"HTTP_AUTHORIZATION": f"Bearer {self.core_access_token()}"}

        unfiltered = self.client.get(
            "/api/v1/superadmin/remittances/?offset=1&limit=100",
            **headers,
        )
        payout_filtered = self.client.get(
            "/api/v1/superadmin/remittances/"
            "?payout_option=twice_weekly&action_filter=need_to_action&offset=1&limit=100",
            **headers,
        )

        self.assertEqual(unfiltered.status_code, 200, unfiltered.data)
        self.assertEqual(payout_filtered.status_code, 200, payout_filtered.data)
        self.assertEqual(
            payout_filtered.data["data"]["action_counts"],
            unfiltered.data["data"]["action_counts"],
        )
        self.assertEqual(
            payout_filtered.data["data"]["payout_counts"],
            unfiltered.data["data"]["payout_counts"],
        )

    def test_superadmin_remittance_payment_list_groups_dates_and_hides_accruing(self):
        self.hotel.core_snapshot = {
            "merchant_verification": {
                "payment_account_number": "999-101",
                "beneficiary_name": "Boston Company Ltd.",
                "bank_name": "KBZ",
                "branch": "Myaynigone",
            },
        }
        self.hotel.save(update_fields=["core_snapshot"])
        Hotel.objects.create(
            core_business_id=7801,
            name="Alpha Hotel Without Remittance",
            package=Hotel.Package.OTA,
        )
        Hotel.objects.create(
            core_business_id=7802,
            name="PMS Hotel Excluded From Payment List",
            package=Hotel.Package.PMS,
        )
        today = timezone.localdate()
        pending = OTARemittance.objects.create(
            hotel=self.hotel,
            period_from=today - timedelta(days=14),
            period_to=today - timedelta(days=8),
            status=OTARemittance.Status.PENDING,
            reference="V77-PAY-26-000001",
            gross_booking_amount=Decimal("1500000"),
            net_remittance_amount=Decimal("1500000"),
        )
        paid = OTARemittance.objects.create(
            hotel=self.hotel,
            period_from=today - timedelta(days=7),
            period_to=today - timedelta(days=1),
            status=OTARemittance.Status.PAID,
            reference="V77-PAY-26-000002",
            gross_booking_amount=Decimal("1260000"),
            net_remittance_amount=Decimal("1260000"),
            paid_at=timezone.now(),
        )
        OTARemittance.objects.create(
            hotel=self.hotel,
            period_from=today,
            period_to=today + timedelta(days=6),
            status=OTARemittance.Status.ACCRUING,
            reference="",
            net_remittance_amount=Decimal("999999"),
        )

        response = self.client.get(
            "/api/v1/superadmin/remittances/payment-list/?offset=1&limit=20",
            HTTP_AUTHORIZATION=f"Bearer {self.core_access_token()}",
        )

        self.assertEqual(response.status_code, 200, response.data)
        data = response.data["data"]
        self.assertEqual(data["count"], 2)
        self.assertEqual(data["payment_counts"], {
            "all": 2,
            "unpaid": 1,
            "no_received": 1,
        })
        for group in data["results"]:
            self.assertEqual(
                {row["hotel_id"] for row in group["hotels"]},
                {self.hotel.id},
            )
        rows = [row for group in data["results"] for row in group["hotels"]]
        remittance_ids = {
            row["remittance"]["id"]
            for row in rows
            if row["remittance"] is not None
        }
        self.assertEqual(remittance_ids, {pending.id, paid.id})
        hotel_rows = [row for row in rows if row["hotel_id"] == self.hotel.id]
        self.assertEqual(hotel_rows[0]["account_number"], "999-101")
        self.assertEqual(hotel_rows[0]["beneficiary_name"], "Boston Company Ltd.")
        self.assertEqual(hotel_rows[0]["bank_or_mobile_wallet_name"], "KBZ")
        self.assertNotIn(Decimal("999999"), {
            amount
            for group in data["results"]
            for amount in group["total_amounts"].values()
        })

        no_received = self.client.get(
            "/api/v1/superadmin/remittances/payment-list/"
            "?payment_filter=no_received&offset=1&limit=20",
            HTTP_AUTHORIZATION=f"Bearer {self.core_access_token()}",
        )
        self.assertEqual(no_received.status_code, 200, no_received.data)
        filtered_rows = [
            row
            for group in no_received.data["data"]["results"]
            for row in group["hotels"]
            if row["remittance"] is not None
        ]
        self.assertEqual(
            [row["remittance"]["id"] for row in filtered_rows],
            [paid.id],
        )

        history = self.client.get(
            "/api/v1/superadmin/remittances/history/?offset=1&limit=20",
            HTTP_AUTHORIZATION=f"Bearer {self.core_access_token()}",
        )
        self.assertEqual(history.status_code, 200, history.data)
        history_data = history.data["data"]
        self.assertNotIn("payment_counts", history_data)
        self.assertNotIn("payment_filter", history_data)
        self.assertEqual(
            {row["id"] for row in history_data["results"]},
            {pending.id, paid.id},
        )

    def test_superadmin_can_update_ota_follow_up_without_history_table(self):
        booking = Booking.objects.create(
            reference="OTA-FOLLOW-UP",
            hotel=self.hotel,
            source=Booking.Source.OTA,
            check_in=self.check_in,
            check_out=self.check_out,
            contact_name="Follow Up Guest",
            contact_phone="092222222",
            grand_total=Decimal("80000"),
        )
        response = self.client.patch(
            f"/api/v1/superadmin/ota-bookings/{booking.id}/follow-up/",
            {"status": "informed", "contact_channel": "phone", "note": "Hotel called."},
            format="json",
            HTTP_AUTHORIZATION=f"Bearer {self.core_access_token()}",
        )

        self.assertEqual(response.status_code, 200, response.data)
        follow_up = OTABookingFollowUp.objects.get(booking=booking)
        self.assertEqual(follow_up.status, OTABookingFollowUp.Status.INFORMED)
        self.assertEqual(follow_up.note, "Hotel called.")
        self.assertEqual(follow_up.informed_by_core_user_id, 9001)
        self.assertIsNotNone(follow_up.informed_at)

    def test_ota_no_show_action_only_updates_boolean_for_ota_and_ota_pms(self):
        headers = {
            "HTTP_X_BOOKING_ADMIN_KEY": "test-admin-key",
            "HTTP_X_BOOKING_BUSINESS_ID": str(self.hotel.core_business_id),
        }
        for index, package in enumerate((Hotel.Package.OTA, Hotel.Package.OTA_PMS), start=1):
            with self.subTest(package=package):
                self.hotel.package = package
                self.hotel.save(update_fields=["package"])
                booking = Booking.objects.create(
                    reference=f"OTA-NO-SHOW-{index}",
                    hotel=self.hotel,
                    source=Booking.Source.OTA,
                    status=Booking.Status.CONFIRMED,
                    check_in=self.check_in,
                    check_out=self.check_out,
                    contact_name="No Show Guest",
                    contact_phone="096666666",
                    grand_total=Decimal("50000"),
                )
                original_updated_at = booking.updated_at

                response = self.client.post(
                    f"/api/v1/admin/bookings/{booking.id}/no-show/",
                    {},
                    format="json",
                    **headers,
                )

                self.assertEqual(response.status_code, 200, response.data)
                self.assertIs(response.data["data"]["is_no_show"], True)
                booking.refresh_from_db()
                self.assertIs(booking.is_no_show, True)
                self.assertEqual(booking.status, Booking.Status.CONFIRMED)
                self.assertEqual(booking.updated_at, original_updated_at)

                cleared = self.client.patch(
                    f"/api/v1/admin/bookings/{booking.id}/no-show/",
                    {"is_no_show": False},
                    format="json",
                    **headers,
                )
                self.assertEqual(cleared.status_code, 200, cleared.data)
                booking.refresh_from_db()
                self.assertIs(booking.is_no_show, False)
                self.assertEqual(booking.status, Booking.Status.CONFIRMED)
                self.assertEqual(booking.updated_at, original_updated_at)

    def test_ota_no_show_action_rejects_pms_booking_without_side_effects(self):
        booking = Booking.objects.create(
            reference="PMS-NO-SHOW-REJECTED",
            hotel=self.hotel,
            source=Booking.Source.PMS,
            status=Booking.Status.CONFIRMED,
            check_in=self.check_in,
            check_out=self.check_out,
            contact_name="PMS Guest",
            contact_phone="097777777",
        )
        response = self.client.post(
            f"/api/v1/admin/bookings/{booking.id}/no-show/",
            {},
            format="json",
            HTTP_X_BOOKING_ADMIN_KEY="test-admin-key",
            HTTP_X_BOOKING_BUSINESS_ID=str(self.hotel.core_business_id),
        )

        self.assertEqual(response.status_code, 400, response.data)
        booking.refresh_from_db()
        self.assertIs(booking.is_no_show, False)
        self.assertEqual(booking.status, Booking.Status.CONFIRMED)

    def test_superadmin_can_mark_ota_booking_no_show_without_changing_status(self):
        booking = Booking.objects.create(
            reference="SUPERADMIN-OTA-NO-SHOW",
            hotel=self.hotel,
            source=Booking.Source.OTA,
            status=Booking.Status.CONFIRMED,
            check_in=self.check_in,
            check_out=self.check_out,
            contact_name="No Show Guest",
            contact_phone="098888888",
        )
        original_updated_at = booking.updated_at
        response = self.client.patch(
            f"/api/v1/superadmin/ota-bookings/{booking.id}/no-show/",
            {"is_no_show": True},
            format="json",
            HTTP_AUTHORIZATION=f"Bearer {self.core_access_token()}",
        )

        self.assertEqual(response.status_code, 200, response.data)
        self.assertIs(response.data["data"]["is_no_show"], True)
        booking.refresh_from_db()
        self.assertIs(booking.is_no_show, True)
        self.assertEqual(booking.status, Booking.Status.CONFIRMED)
        self.assertEqual(booking.updated_at, original_updated_at)

    def test_superadmin_ota_dashboard_has_daily_counts_amounts_and_pagination(self):
        self.hotel.phone = "stale-phone"
        self.hotel.address = "stale-address"
        self.hotel.core_snapshot = {
            "merchant_verification": {
                "business_contact_phone_number": "+959222222222",
                "business_contact_email": "merchant-contact@example.com",
                "hotel_address": "Merchant Hotel Address, Yangon",
            }
        }
        self.hotel.save(update_fields=["phone", "address", "core_snapshot"])
        Booking.objects.create(
            reference="OTA-DASHBOARD",
            hotel=self.hotel,
            source=Booking.Source.OTA,
            status=Booking.Status.CONFIRMED,
            check_in=self.check_in,
            check_out=self.check_out,
            contact_name="Dashboard Guest",
            contact_phone="093333333",
            currency="MMK",
            grand_total=Decimal("125000"),
        )
        Booking.objects.create(
            reference="OTA-DASHBOARD-PENDING",
            hotel=self.hotel,
            source=Booking.Source.OTA,
            status=Booking.Status.PENDING_PAYMENT,
            check_in=self.check_in,
            check_out=self.check_out,
            contact_name="Pending Dashboard Guest",
            contact_phone="094444444",
            currency="MMK",
            grand_total=Decimal("500000"),
        )
        Booking.objects.create(
            reference="OTA-DASHBOARD-CANCELED",
            hotel=self.hotel,
            source=Booking.Source.OTA,
            status=Booking.Status.CANCELED,
            check_in=self.check_in,
            check_out=self.check_out,
            contact_name="Canceled Dashboard Guest",
            contact_phone="095555555",
            currency="MMK",
            grand_total=Decimal("700000"),
        )
        response = self.client.get(
            "/api/v1/superadmin/ota-booking-dashboard/?offset=1&limit=20",
            HTTP_AUTHORIZATION=f"Bearer {self.core_access_token()}",
        )

        self.assertEqual(response.status_code, 200, response.data)
        data = response.data["data"]
        self.assertEqual(data["offset"], 1)
        self.assertEqual(data["limit"], 20)
        row = next(item for item in data["results"] if item["hotel"]["id"] == self.hotel.id)
        self.assertEqual(row["hotel"]["phone"], "+959222222222")
        self.assertEqual(row["hotel"]["email"], "merchant-contact@example.com")
        self.assertEqual(row["hotel"]["address"], "Merchant Hotel Address, Yangon")
        self.assertEqual(row["period_count"], 1)
        self.assertEqual(row["period_amounts_by_currency"]["MMK"], 125000.0)
        self.assertEqual(row["daily"][-1]["count"], 1)
        self.assertEqual(row["daily"][-1]["amounts_by_currency"]["MMK"], 125000.0)
        self.assertEqual(data["summary"]["today_ota"], 1)
        self.assertEqual(data["summary"]["period_ota"], 1)
        self.assertEqual(data["summary"]["today_ota_hotels"], 1)
        self.assertEqual(data["summary"]["period_ota_hotels"], 1)
        self.assertEqual(data["summary"]["last_7_days_hotels"], 1)
        self.assertEqual(data["summary"]["refund_hotels"], 0)
        self.assertEqual(data["summary"]["inactive_hotels"], 0)
        self.assertEqual(data["summary"]["ota_only_hotels"], 0)
        self.assertEqual(data["summary"]["ota_pms_hotels"], 1)

    def test_superadmin_ota_dashboard_supports_all_ui_sort_orders(self):
        self.hotel.name = "Alpha Hotel"
        self.hotel.save(update_fields=["name"])
        zulu_hotel = Hotel.objects.create(
            core_business_id=7800,
            name="Zulu Hotel",
            package=Hotel.Package.OTA,
        )

        def create_ota(reference, hotel):
            return Booking.objects.create(
                reference=reference,
                hotel=hotel,
                source=Booking.Source.OTA,
                status=Booking.Status.CONFIRMED,
                check_in=self.check_in,
                check_out=self.check_out,
                contact_name="Sort Guest",
                contact_phone="091111111",
                currency="MMK",
                grand_total=Decimal("10000"),
            )

        create_ota("SORT-ALPHA-TODAY", self.hotel)
        for index in range(3):
            old_booking = create_ota(f"SORT-ALPHA-OLD-{index}", self.hotel)
            Booking.objects.filter(pk=old_booking.pk).update(
                created_at=timezone.now() - timedelta(days=100 + index),
            )
        create_ota("SORT-ZULU-TODAY-1", zulu_hotel)
        create_ota("SORT-ZULU-TODAY-2", zulu_hotel)

        headers = {"HTTP_AUTHORIZATION": f"Bearer {self.core_access_token()}"}

        def hotel_names(ordering):
            response = self.client.get(
                f"/api/v1/superadmin/ota-booking-dashboard/?ordering={ordering}&offset=1&limit=20",
                **headers,
            )
            self.assertEqual(response.status_code, 200, response.data)
            return [row["hotel"]["name"] for row in response.data["data"]["results"]]

        self.assertEqual(hotel_names("hotel_asc")[:2], ["Alpha Hotel", "Zulu Hotel"])
        self.assertEqual(hotel_names("hotel_desc")[:2], ["Zulu Hotel", "Alpha Hotel"])
        self.assertEqual(hotel_names("today_max")[:2], ["Zulu Hotel", "Alpha Hotel"])
        self.assertEqual(hotel_names("weekly_max")[:2], ["Zulu Hotel", "Alpha Hotel"])
        self.assertEqual(hotel_names("total_max")[:2], ["Alpha Hotel", "Zulu Hotel"])


class DemoSeedCommandTests(TestCase):
    def test_seed_demo_data_is_idempotent_and_builds_complete_flow(self):
        output = StringIO()
        call_command("seed_demo_data", stdout=output)
        call_command("seed_demo_data", stdout=output)

        hotel = Hotel.objects.get(core_business_id=990001)
        room_type = RoomType.objects.get(hotel=hotel, core_room_type_id=990001 * 100 + 1)
        self.assertEqual(Hotel.objects.filter(core_business_id__in=[990001, 990002, 990003]).count(), 3)
        self.assertEqual(PhysicalRoom.objects.filter(hotel=hotel).count(), 10)
        self.assertEqual(room_type.rate_plans.count(), 3)
        self.assertEqual(hotel.meal_plans.count(), 5)
        self.assertEqual(room_type.meal_plan_links.count(), 5)
        self.assertTrue(room_type.meal_plan_links.filter(meal_plan__included_meals=["breakfast"], is_included=True, is_default=True).exists())
        self.assertEqual(room_type.rate_plans.filter(source=RatePlan.Source.CORE, is_default=True).count(), 2)
        self.assertEqual(room_type.rate_plans.filter(source=RatePlan.Source.BOOKING, is_default=False).count(), 1)
        self.assertEqual(Booking.objects.filter(hotel=hotel, reference__startswith="DEMO-").count(), 4)
        self.assertEqual(Booking.objects.get(reference="DEMO-UNASSIGNED-001").rooms.get().meal_plan_snapshot["name"], "Half Board")
        self.assertTrue(RatePeriod.objects.filter(rate_plan__room_type=room_type, name="Demo High Season").exists())
        self.assertTrue(DailyRate.objects.filter(rate_plan__room_type=room_type).exists())
        self.assertEqual(PhysicalRoom.objects.get(hotel=hotel, room_number="807").status, PhysicalRoom.Status.OCCUPIED)
        self.assertEqual(PhysicalRoom.objects.get(hotel=hotel, room_number="806").status, PhysicalRoom.Status.CLEANING)
        self.assertEqual(PhysicalRoom.objects.get(hotel=hotel, room_number="810").status, PhysicalRoom.Status.OUT_OF_SERVICE)
        self.assertIn("Visit77 Direct Booking demo data is ready", output.getvalue())
