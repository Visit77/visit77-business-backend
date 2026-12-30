from datetime import timedelta, datetime, time
from zoneinfo import ZoneInfo
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework.exceptions import ValidationError
from booking.models import (Booking, BookingRoom, PhysicalRoom, RoomType, RoomAssignment,
    DailyInventory, OTAPhysicalRoomClosure)
from booking.services import ota_sellable_room_count_for_date, create_booking, _available_physical_rooms_for_booking_room


@override_settings(BOOKING_ADMIN_API_KEY='ota-key',BOOKING_REQUIRE_BUSINESS_SCOPE=True)
class OTARoomQuantityClosureTests(TestCase):
    def setUp(self):
        from booking.tests import BookingServiceTests
        BookingServiceTests.setUp(self)
        self.client=APIClient()
        self.headers={'HTTP_X_BOOKING_ADMIN_KEY':'ota-key','HTTP_X_BOOKING_BUSINESS_ID':'77'}
        self.base='/api/v1/admin/ota-rooms/'
        self.rooms=[PhysicalRoom.objects.create(hotel=self.hotel,room_type=self.room_type,room_number=f'R{i}') for i in range(2)]
        self.empty=RoomType.objects.create(hotel=self.hotel,core_room_type_id=999,name='Empty')
        self.unselected=PhysicalRoom.objects.create(hotel=self.hotel,room_type=self.empty,room_number='OFF',ota_enabled=False)
        self.day=self.check_in

    def get(self,path,params=None):return self.client.get(self.base+path,params or {},**self.headers)
    def post(self,path,data):return self.client.post(self.base+path,data,format='json',**self.headers)
    def close(self,**changes):
        payload={'physical_room_ids':[self.rooms[0].pk],'closure_mode':'close_now'}
        payload.update(changes)
        return self.post('closures/',payload)
    def schedule(self,**changes):
        return self.close(closure_mode='scheduled',start_date=str(self.day),end_date=str(self.day+timedelta(days=1)),**changes)
    def reservation(self,source='ota',status='confirmed',**changes):
        values=dict(hotel=self.hotel,source=source,status=status,reference='RES',inventory_mode='physical_room',
            check_in=self.day,check_out=self.day+timedelta(days=2))
        values.update(changes)
        booking=Booking.objects.create(**values)
        room=BookingRoom.objects.create(booking=booking,room_type=self.room_type,rate_plan=self.rate_plan)
        assignment=RoomAssignment.objects.create(booking_room=room,physical_room=self.rooms[0])
        return booking,room,assignment

    def test_quantity_includes_every_type_even_with_zero_ota_rooms(self):
        response=self.get('room-quantity/')
        self.assertEqual(response.status_code,200,response.data)
        data=response.data['data'];types={r['id']:r for r in data['room_types']}
        self.assertEqual(set(types),{self.room_type.pk,self.empty.pk})
        self.assertEqual(types[self.empty.pk]['ota_room_count'],0)
        self.assertEqual(types[self.empty.pk]['rooms'],[])
        self.assertEqual(data['total_ota_room_count'],2)
        self.assertEqual(data['total_booking_count'],0)

    def test_quantity_excludes_archived_types_and_their_rooms_from_totals(self):
        archived = RoomType.objects.create(hotel=self.hotel, core_room_type_id=1000,
            name='Archived', core_active=False)
        PhysicalRoom.objects.create(hotel=self.hotel, room_type=archived,
            room_number='ARCHIVED', ota_enabled=True)
        response = self.get('room-quantity/')
        self.assertEqual(response.status_code, 200, response.data)
        data = response.data['data']
        self.assertEqual({row['id'] for row in data['room_types']}, {self.room_type.pk, self.empty.pk})
        self.assertEqual(data['total_ota_room_count'], 2)
        filtered = self.get('room-quantity/', {'room_type_id': archived.pk})
        self.assertEqual(filtered.status_code, 200, filtered.data)
        self.assertEqual(filtered.data['data']['room_types'], [])
        self.assertEqual(filtered.data['data']['total_ota_room_count'], 0)

    def test_close_now_condition_and_reopen_change_ota_not_pms_state(self):
        response=self.close()
        self.assertEqual(response.status_code,201,response.data)
        self.rooms[0].refresh_from_db();self.assertFalse(self.rooms[0].ota_sale_open)
        self.assertEqual(self.rooms[0].status,'vacant')
        self.assertEqual(ota_sellable_room_count_for_date(self.room_type,self.day),1)
        row=self.get(f'rooms/{self.rooms[0].pk}/').data['data']
        self.assertEqual(row['close_status'],'close_now');self.assertTrue(row['is_closed'])
        data=self.get('room-quantity/').data['data']
        self.assertEqual(data['total_closed_room_count'],1)
        response=self.post('reopen/',{'physical_room_ids':[self.rooms[0].pk]})
        self.assertEqual(response.status_code,200,response.data)
        self.assertEqual(response.data['data']['reopened_room_ids'],[self.rooms[0].pk])
        self.assertEqual(ota_sellable_room_count_for_date(self.room_type,self.day),2)

    def test_scheduled_range_is_inclusive_and_ota_assignment_obeys_it(self):
        response=self.schedule();self.assertEqual(response.status_code,201,response.data)
        row=self.get(f'rooms/{self.rooms[0].pk}/').data['data']
        self.assertEqual(row['close_status'],'scheduled_close');self.assertFalse(row['is_closed'])
        for offset,count in [(-1,2),(0,1),(1,1),(2,2)]:
            self.assertEqual(ota_sellable_room_count_for_date(self.room_type,self.day+timedelta(days=offset)),count)
        booking=Booking.objects.create(hotel=self.hotel,source='ota',reference='SEARCH',status='confirmed',
            check_in=self.day,check_out=self.day+timedelta(days=1))
        booked=BookingRoom.objects.create(booking=booking,room_type=self.room_type,rate_plan=self.rate_plan)
        self.assertEqual([r.pk for r in _available_physical_rooms_for_booking_room(booked)],[self.rooms[1].pk])
        Booking.objects.filter(pk=booking.pk).update(source='pms')
        booked.booking.refresh_from_db()
        self.assertEqual({r.pk for r in _available_physical_rooms_for_booking_room(booked)},{r.pk for r in self.rooms})

    def test_schedule_reopen_cancels_future_condition_and_filters_match_hourly(self):
        self.schedule()
        selected=self.get('rooms/',{'room_type_id':self.room_type.pk,'reopen':True})
        self.assertEqual([r['id'] for r in selected.data['data']],[self.rooms[0].pk])
        available=self.get('rooms/',{'room_type_id':self.room_type.pk,'close':True})
        self.assertEqual([r['id'] for r in available.data['data']],[self.rooms[1].pk])
        legacy_selection=self.get('selection/',{'room_type_id':self.room_type.pk,'reopen':True})
        self.assertEqual([r['id'] for r in legacy_selection.data['data']],[self.rooms[0].pk])
        self.assertEqual(self.get('rooms/',{'close':True,'reopen':True}).status_code,400)
        self.post('reopen/',{'physical_room_ids':[self.rooms[0].pk]})
        self.assertFalse(OTAPhysicalRoomClosure.objects.filter(is_active=True).exists())
        self.assertEqual(ota_sellable_room_count_for_date(self.room_type,self.day),2)

    def test_one_condition_and_mixed_close_are_atomic(self):
        self.schedule()
        response=self.close(physical_room_ids=[r.pk for r in self.rooms])
        self.assertEqual(response.status_code,400,response.data)
        self.rooms[1].refresh_from_db();self.assertTrue(self.rooms[1].ota_sale_open)
        self.assertEqual(OTAPhysicalRoomClosure.objects.filter(is_active=True).count(),1)
        self.assertEqual(self.schedule().status_code,400)

    def test_active_ota_reservation_blocks_close_but_cancelled_or_expired_hold_does_not(self):
        booking,booked,assignment=self.reservation()
        self.assertEqual(self.close().status_code,400)
        self.assertEqual(self.schedule().status_code,400)
        self.assertFalse(OTAPhysicalRoomClosure.objects.exists())
        Booking.objects.filter(pk=booking.pk).update(status='pending_payment',hold_expires_at=timezone.now()-timedelta(seconds=1))
        self.assertEqual(self.schedule().status_code,201)

    def test_pms_reservation_is_not_changed_by_ota_online_sale_close(self):
        booking,booked,assignment=self.reservation(source='pms')
        response=self.schedule()
        self.assertEqual(response.status_code,201,response.data)
        booking.refresh_from_db();assignment.refresh_from_db()
        self.assertEqual(booking.status,'confirmed');self.assertIsNone(assignment.released_at)

    def test_unassigned_inventory_commitments_prevent_unsafe_close(self):
        DailyInventory.objects.update_or_create(room_type=self.room_type,stay_date=self.day,
            defaults={'total_rooms':2,'reserved_rooms':2})
        response=self.schedule();self.assertEqual(response.status_code,400,response.data)
        self.assertFalse(OTAPhysicalRoomClosure.objects.exists())
        self.assertTrue(PhysicalRoom.objects.get(pk=self.rooms[0].pk).ota_sale_open)

    def test_all_selection_validation_and_wrong_business_scope(self):
        response=self.close(physical_room_ids=[],close_all=True,room_type_id=self.room_type.pk)
        # close_all requires no explicit IDs.
        self.assertEqual(response.status_code,400)
        response=self.post('closures/',{'close_all':True,'room_type_id':self.room_type.pk,'closure_mode':'close_now'})
        self.assertEqual(response.status_code,201,response.data)
        self.assertEqual(len(response.data['data']),2)
        response=self.post('reopen/',{'reopen_all':True,'room_type_id':self.room_type.pk})
        self.assertEqual(response.status_code,200,response.data)
        self.assertEqual(response.data['data']['reopened_room_count'],2)
        self.assertEqual(self.close(physical_room_ids=[self.unselected.pk]).status_code,400)
        self.assertEqual(self.get('room-quantity/',{'room_type_id':999999}).status_code,404)
        self.assertEqual(self.client.get(self.base+'room-quantity/').status_code,403)
        self.hotel.inventory_mode='room_type_count';self.hotel.save(update_fields=['inventory_mode'])
        self.assertEqual(self.get('room-quantity/').status_code,400)

    def test_expired_closure_is_available_and_can_receive_new_condition(self):
        now=timezone.now()
        old=OTAPhysicalRoomClosure.objects.create(physical_room=self.rooms[0],start_at=now-timedelta(days=2),end_at=now-timedelta(days=1))
        self.assertEqual(self.get(f'rooms/{self.rooms[0].pk}/').data['data']['close_status'],'available_now')
        self.assertEqual(self.close().status_code,201)
        old.refresh_from_db();self.assertFalse(old.is_active)
        self.assertEqual(OTAPhysicalRoomClosure.objects.filter(is_active=True).count(),1)

    def test_old_sale_status_api_and_new_closures_interoperate(self):
        response=self.post(f'{self.rooms[0].pk}/sale-status/',{'action':'close'})
        self.assertEqual(response.status_code,200,response.data)
        self.assertTrue(OTAPhysicalRoomClosure.objects.filter(is_active=True).exists())
        self.post('reopen/',{'physical_room_ids':[self.rooms[0].pk]})
        self.assertTrue(PhysicalRoom.objects.get(pk=self.rooms[0].pk).ota_sale_open)
        self.schedule()
        response=self.post(f'{self.rooms[0].pk}/sale-status/',{'action':'open'})
        self.assertEqual(response.status_code,200,response.data)
        self.assertFalse(OTAPhysicalRoomClosure.objects.filter(is_active=True).exists())

    def test_booking_counts_are_status_limited_deduplicated_and_include_zero_cards(self):
        booking,booked,assignment=self.reservation()
        RoomAssignment.objects.create(booking_room=booked,physical_room=self.rooms[1])
        data=self.get('room-quantity/').data['data']
        self.assertEqual(data['total_booking_count'],1)
        card=next(r for r in data['room_types'] if r['id']==self.room_type.pk)
        self.assertEqual(card['booking_count'],1)
        self.assertEqual([r['booking_count'] for r in card['rooms']],[1,1])
        Booking.objects.filter(pk=booking.pk).update(status='pending_payment')
        self.assertEqual(self.get('room-quantity/').data['data']['total_booking_count'],0)

    def test_closed_dates_are_revalidated_before_estimate_and_booking_hold(self):
        from booking.tests import BookingServiceTests
        from booking.services import estimate_booking
        self.schedule()
        data=BookingServiceTests.payload(self)
        data['rooms'][0].update(quantity=2,adults=4,extra_beds=0)
        before=Booking.objects.count()
        with self.assertRaisesMessage(ValidationError,'online sales are closed'):
            estimate_booking(data)
        with self.assertRaisesMessage(ValidationError,'online sales are closed'):
            create_booking(data)
        self.assertEqual(Booking.objects.count(),before)
        self.post('reopen/',{'physical_room_ids':[self.rooms[0].pk]})
        booking,created=create_booking(data)
        self.assertTrue(created)
        self.assertEqual(booking.rooms.get().quantity,2)

    def test_legacy_closed_flags_are_tracked_without_changing_count_mode_rooms(self):
        from importlib import import_module
        from django.apps import apps
        from django.db import connection
        from types import SimpleNamespace
        from booking.models import Hotel
        PhysicalRoom.objects.filter(pk=self.rooms[0].pk).update(ota_sale_open=False)
        other=Hotel.objects.create(core_business_id=999,name='Count hotel',inventory_mode='room_type_count')
        rt=RoomType.objects.create(hotel=other,core_room_type_id=888,name='Count type')
        count_room=PhysicalRoom.objects.create(hotel=other,room_type=rt,room_number='COUNT',ota_sale_open=False)
        migration=import_module('booking.migrations.0104_otaphysicalroomclosure')
        migration.track_existing_closed_rooms(apps,SimpleNamespace(connection=connection))
        self.assertTrue(OTAPhysicalRoomClosure.objects.filter(physical_room=self.rooms[0]).exists())
        self.assertFalse(OTAPhysicalRoomClosure.objects.filter(physical_room=count_room).exists())
        count_room.refresh_from_db();self.assertFalse(count_room.ota_sale_open)

    def test_schedule_after_a_current_guests_expected_checkout_is_allowed(self):
        today=timezone.localdate()
        self.reservation(status='checked_in',check_in=today,check_out=today+timedelta(days=1))
        response=self.schedule()
        self.assertEqual(response.status_code,201,response.data)

    def test_closures_reopen_alias_uses_same_reopen_behavior(self):
        self.assertEqual(self.close().status_code, 201)
        response = self.post('closures/reopen/', {'room_type_id': self.room_type.pk,
            'physical_room_ids': [self.rooms[0].pk], 'close_all': False})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['data']['reopened_room_ids'], [self.rooms[0].pk])
        self.rooms[0].refresh_from_db()
        self.assertTrue(self.rooms[0].ota_sale_open)
        self.assertFalse(OTAPhysicalRoomClosure.objects.filter(physical_room=self.rooms[0], is_active=True).exists())
