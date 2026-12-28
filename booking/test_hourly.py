from datetime import timedelta, datetime, time
from decimal import Decimal
from unittest.mock import patch
from zoneinfo import ZoneInfo
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework.exceptions import ValidationError
from booking.models import (Hotel, RoomType, RatePlan, PhysicalRoom, Booking, BookingRoom, RoomAssignment,
    HourlyPackage, HourlyPackageRoomType, HourlyRate, HourlyRoom, HourlyStay, HourlyClosure, Payment)
from booking.hourly_services import assert_overnight_capacity
from booking.services import expire_pending_bookings


@override_settings(BOOKING_ADMIN_API_KEY='hourly-key', BOOKING_REQUIRE_BUSINESS_SCOPE=True)
class HourlyTests(TestCase):
    def setUp(self):
        self.hotel = Hotel.objects.create(core_business_id=77, name='Hourly Hotel', package='ota_pms', inventory_mode='physical_room')
        self.room_type = RoomType.objects.create(hotel=self.hotel, core_room_type_id=7, name='Double', default_inventory=2, room_price_setup=True, local_mmk_price=50000)
        self.plan = RatePlan.objects.create(room_type=self.room_type, name='Overnight', code='local', base_price=50000)
        self.rooms = [PhysicalRoom.objects.create(hotel=self.hotel, room_type=self.room_type, room_number=str(n)) for n in [101,102]]
        self.package = HourlyPackage.objects.create(hotel=self.hotel, name='Package A', cleaning_minutes=30)
        HourlyPackageRoomType.objects.create(package=self.package, room_type=self.room_type)
        for room in self.rooms:
            HourlyRoom.objects.create(physical_room=room)
        self.rate = HourlyRate.objects.create(package=self.package, kind='hourly', available_24_hours=True,
            prices=[{'hours': n, 'price': str(n*10000)} for n in range(1,7)])
        self.client = APIClient()
        self.headers = {'HTTP_X_BOOKING_ADMIN_KEY':'hourly-key', 'HTTP_X_BOOKING_BUSINESS_ID':'77'}
        self.day = timezone.localdate()+timedelta(days=3)
        self.start = datetime.combine(self.day,time(9),tzinfo=ZoneInfo('Asia/Yangon'))
        self.base = '/api/v1/admin/hourly/'
        self.payload = {'hotel_id':self.hotel.pk,'package_id':self.package.pk,'room_type_id':self.room_type.pk,
            'rate_type':'hourly','hourly_rate_id':self.rate.pk,'start_at':self.start.isoformat(),
            'duration_hours':3,'quantity':1,'contact_name':'Guest','contact_phone':'09111','contact_email':'guest@example.com'}

    def post(self,path,payload,**extra):
        return self.client.post(self.base+path,payload,format='json',**self.headers,**extra)

    def book(self, **changes):
        response = self.post('bookings/',dict(self.payload,**changes))
        self.assertEqual(response.status_code,201,response.data)
        return HourlyStay.objects.get(booking_id=response.data['data']['id'])

    def test_rate_six_total_prices_response(self):
        self.rate.delete()
        payload={'currency':'MMK','available_24_hours':False,'start_time':'08:00','end_time':'17:00',
            'prices':[{'hours':n,'price':n*10000} for n in range(1,7)]}
        response=self.post(f'packages/{self.package.pk}/hourly-rates/',payload)
        self.assertEqual(response.status_code,201,response.data)
        self.assertEqual(response.data['status_code'],201)
        self.assertEqual(response.data['data']['prices'][-1],{'hours':6,'price':60000.0})
        self.assertEqual(response.data['data']['currency'],'MMK')
        payload['start_time']='16:00';payload['end_time']='23:00'
        self.assertEqual(self.post(f'packages/{self.package.pk}/hourly-rates/',payload).status_code,400)
        payload['start_time']='17:00'
        self.assertEqual(self.post(f'packages/{self.package.pk}/hourly-rates/',payload).status_code,201)

    def test_all_day_exclusive_and_duration_validation(self):
        path=f'packages/{self.package.pk}/hourly-rates/'
        self.assertEqual(self.post(path,{'currency':'MMK','available_24_hours':True,'prices':[{'hours':1,'price':1}]}).status_code,400)
        self.rate.delete()
        for prices in [[],[{'hours':7,'price':10}],[{'hours':1,'price':10},{'hours':1,'price':20}], [{'hours':1,'price':0}]]:
            self.assertEqual(self.post(path,{'currency':'MMK','available_24_hours':True,'prices':prices}).status_code,400)

    def test_fixed_rates_and_night_crosses_midnight(self):
        response=self.post(f'packages/{self.package.pk}/day-rate/',{'currency':'MMK','start_time':'08:00','end_time':'17:00','price':50000})
        self.assertEqual(response.status_code,201,response.data)
        self.assertEqual(self.post(f'packages/{self.package.pk}/night-rate/',{'currency':'MMK','start_time':'16:00','end_time':'07:00','price':60000}).status_code,400)
        response=self.post(f'packages/{self.package.pk}/night-rate/',{'currency':'MMK','start_time':'19:00','end_time':'07:00','price':60000,'breakfast_included':True})
        self.assertEqual(response.status_code,201,response.data)
        response=self.post('estimate/',dict(self.payload,rate_type='night',start_at=self.start.replace(hour=19).isoformat()))
        self.assertEqual(response.status_code,200,response.data)
        self.assertEqual(datetime.fromisoformat(response.data['data']['end_at']).date(), self.day+timedelta(days=1))
        self.assertTrue(response.data['data']['breakfast_included'])

    def test_window_fit_and_optional_durations(self):
        self.rate.available_24_hours=False;self.rate.start_time=time(8);self.rate.end_time=time(17)
        self.rate.prices=[{'hours':3,'price':'20000'}];self.rate.save()
        self.assertEqual(self.post('estimate/',dict(self.payload,duration_hours=1)).status_code,400)
        self.assertEqual(self.post('estimate/',dict(self.payload,start_at=self.start.replace(hour=15).isoformat())).status_code,400)
        response=self.post('estimate/',self.payload)
        self.assertEqual(response.status_code,200,response.data)
        self.assertEqual(response.data['data']['grand_total'],20000)

    def test_cross_midnight_hourly_window(self):
        self.rate.available_24_hours=False;self.rate.start_time=time(20);self.rate.end_time=time(6);self.rate.save()
        response=self.post('estimate/',dict(self.payload,start_at=self.start.replace(hour=1).isoformat()))
        self.assertEqual(response.status_code,200,response.data)
        self.assertEqual(self.post('estimate/',dict(self.payload,start_at=self.start.replace(hour=5).isoformat())).status_code,400)

    def test_booking_holds_actual_rooms_and_buffer_then_expires(self):
        stay=self.book(quantity=2)
        self.assertEqual(stay.reservations.count(),2)
        self.assertEqual(stay.booking.invoices.get().total,60000)
        self.assertEqual(self.post('estimate/',self.payload).status_code,400)
        self.assertEqual(self.post('estimate/',dict(self.payload,start_at=(self.start+timedelta(hours=3)).isoformat())).status_code,400)
        response=self.post('estimate/',dict(self.payload,start_at=(self.start+timedelta(hours=3,minutes=30)).isoformat()))
        self.assertEqual(response.status_code,200,response.data)
        Booking.objects.filter(pk=stay.booking_id).update(hold_expires_at=timezone.now()-timedelta(seconds=1))
        self.assertEqual(expire_pending_bookings(),1)
        self.assertEqual(self.post('estimate/',self.payload).status_code,200)

    def test_cash_payment_checkin_checkout_and_snapshot(self):
        stay=self.book()
        self.rate.prices=[{'hours':3,'price':'99999'}];self.rate.save()
        response=self.post(f'bookings/{stay.booking_id}/payments/',{'amount':30000,'provider':'cash'})
        self.assertEqual(response.status_code,200,response.data)
        self.assertEqual(response.data['data']['status'],'confirmed')
        self.assertEqual(response.data['data']['grand_total'],30000)
        with patch('booking.hourly_views.timezone.now',return_value=self.start+timedelta(minutes=1)):
            response=self.post(f'bookings/{stay.booking_id}/check-in/',{})
            self.assertEqual(response.status_code,200,response.data)
            response=self.post(f'bookings/{stay.booking_id}/check-out/',{})
            self.assertEqual(response.status_code,200,response.data)
        room=stay.reservations.get().physical_room;room.refresh_from_db()
        self.assertEqual(room.status,'cleaning')
        self.assertEqual(self.post(f'rooms/{room.pk}/ready/',{}).status_code,200)

    @patch('booking.views.CoreClient.post',return_value={'checkout_url':'https://checkout.example/test'})
    def test_public_checkout_webhook_confirms_idempotently(self, core):
        response=self.client.post('/api/v1/public/hourly/bookings/',self.payload,format='json')
        self.assertEqual(response.status_code,201,response.data)
        token=response.data['data']['public_token']; bid=response.data['data']['id']
        self.assertNotIn('rooms',response.data['data'])
        url=f'/api/v1/public/hourly/bookings/{token}/aya-payment/'
        response=self.client.post(url,{},format='json')
        self.assertEqual(response.status_code,200,response.data)
        self.assertEqual(response.data['data']['booking']['status'],'waiting_payment')
        payload={'booking_id':bid,'business_id':77,'payment':{'amount':'30000','currency':'MMK','payment_reference':'HR-001','provider':'aya','status':'success'},'aya':{'status_code':'00'}}
        for expected in [201,200]:
            response=self.client.post('/api/v1/admin/payments/core-success/',payload,format='json',HTTP_X_BOOKING_ADMIN_KEY='hourly-key')
            self.assertEqual(response.status_code,expected,response.data)
        self.assertEqual(Payment.objects.filter(booking_id=bid).count(),1)
        self.assertEqual(Booking.objects.get(pk=bid).status,'confirmed')

    def test_closure_scope_and_existing_booking_conflicts(self):
        stay=self.book(physical_room_ids=[self.rooms[0].pk])
        payload={'physical_room':self.rooms[0].pk,'start_at':self.start.isoformat(),'end_at':(self.start+timedelta(hours=4)).isoformat()}
        self.assertEqual(self.post('closures/',payload).status_code,400)
        payload['physical_room']=self.rooms[1].pk
        response=self.post('closures/',payload)
        self.assertEqual(response.status_code,201,response.data)
        self.assertEqual(self.post('estimate/',self.payload).status_code,400)
        response=self.client.delete(self.base+f"closures/{response.data['data']['id']}/",**self.headers)
        self.assertEqual(response.status_code,200)
        self.assertEqual(self.post('estimate/',self.payload).status_code,200)

    def overnight(self, quantity=1):
        booking=Booking.objects.create(hotel=self.hotel,source='pms',reference='NIGHT-'+str(Booking.objects.count()),
            status='confirmed',check_in=self.day,check_out=self.day+timedelta(days=1),contact_name='Night',contact_phone='09')
        br=BookingRoom.objects.create(booking=booking,room_type=self.room_type,rate_plan=self.plan,quantity=quantity)
        return booking,br

    def test_overnight_room_assignment_blocks_hourly_with_exact_times(self):
        booking,br=self.overnight()
        RoomAssignment.objects.create(booking_room=br,physical_room=self.rooms[0])
        self.assertEqual(self.post('estimate/',dict(self.payload,quantity=2)).status_code,400) # buffer until 12:30 overlaps noon check-in
        response=self.post('estimate/',dict(self.payload,quantity=2,duration_hours=2))
        self.assertEqual(response.status_code,200,response.data) # 09:00 to 11:30, before noon

    def test_hourly_blocks_overnight_assignment_and_unassigned_capacity(self):
        stay=self.book(start_at=self.start.replace(hour=14).isoformat(),physical_room_ids=[self.rooms[0].pk])
        booking,br=self.overnight()
        with self.assertRaises(ValidationError):
            RoomAssignment.objects.create(booking_room=br,physical_room=self.rooms[0])
        RoomAssignment.objects.create(booking_room=br,physical_room=self.rooms[1])
        with self.assertRaises(ValidationError):
            assert_overnight_capacity(self.room_type,self.day,self.day+timedelta(days=1),1,'ota')

    def test_unassigned_overnight_hold_preserves_capacity(self):
        self.overnight(quantity=2)
        self.assertEqual(self.post('estimate/',dict(self.payload,start_at=self.start.replace(hour=14).isoformat())).status_code,400)

    def test_auth_tenant_scope_and_ota_count_mode_independence(self):
        self.assertEqual(self.client.get(self.base+'packages/').status_code,403)
        self.assertEqual(self.client.get(self.base+'packages/',HTTP_X_BOOKING_ADMIN_KEY='hourly-key').status_code,403)
        other=Hotel.objects.create(core_business_id=88,name='Other')
        headers=dict(self.headers,HTTP_X_BOOKING_BUSINESS_ID='88')
        self.assertEqual(self.client.get(self.base+f'packages/{self.package.pk}/',**headers).status_code,404)
        self.hotel.inventory_mode='room_type_count';self.hotel.save()
        self.assertEqual(self.post('estimate/',self.payload).status_code,200)

    def test_room_type_unique_package_and_public_ids(self):
        other=HourlyPackage.objects.create(hotel=self.hotel,name='B')
        response=self.client.put(self.base+f'packages/{other.pk}/room-types/',{'room_type_ids':[self.room_type.pk]},format='json',**self.headers)
        self.assertEqual(response.status_code,400,response.data)
        self.assertEqual(self.post('estimate/',dict(self.payload,package_id=999999)).status_code,400)
        response=self.client.get(f'/api/v1/public/hourly/hotels/{self.hotel.pk}/packages/')
        self.assertEqual(response.status_code,200,response.data)
        selected=next(row for row in response.data['data'] if row['id']==self.package.pk)
        self.assertEqual(selected['room_types'][0]['id'],self.room_type.pk)

    def test_idempotency_pagination_and_cancel(self):
        first=self.post('bookings/',self.payload,HTTP_IDEMPOTENCY_KEY='hourly-unique')
        second=self.post('bookings/',self.payload,HTTP_IDEMPOTENCY_KEY='hourly-unique')
        self.assertEqual(first.status_code,201,first.data);self.assertEqual(second.status_code,200,second.data)
        self.assertEqual(first.data['data']['id'],second.data['data']['id'])
        response=self.client.get(self.base+'bookings/?limit=1&offset=1',**self.headers)
        self.assertEqual(response.data['count'],1,response.data)
        bid=first.data['data']['id']
        self.assertEqual(self.post(f'bookings/{bid}/cancel/',{}).status_code,200)
        self.assertEqual(self.post('estimate/',dict(self.payload,quantity=2)).status_code,200)

    def test_late_reconciliation_restores_only_if_rooms_still_available(self):
        stay=self.book()
        Booking.objects.filter(pk=stay.booking_id).update(status='expired',hold_expires_at=timezone.now()-timedelta(minutes=1))
        payload={'booking_id':str(stay.booking_id),'business_id':77,'reconcile':True,
            'payment':{'amount':'30000','currency':'MMK','payment_reference':'LATE-HR','provider':'aya','status':'success'},
            'aya':{'status_code':'00'}}
        response=self.client.post(self.base+'payments/core-success/',payload,format='json',HTTP_X_BOOKING_ADMIN_KEY='hourly-key')
        self.assertEqual(response.status_code,201,response.data)
        stay.booking.refresh_from_db()
        self.assertEqual(stay.booking.status,'confirmed')
        self.assertEqual(stay.booking.hourly_notifications.filter(event='payment_received').count(),1)

    def test_late_payment_cannot_displace_another_booking(self):
        stay=self.book(quantity=2)
        Booking.objects.filter(pk=stay.booking_id).update(status='expired',hold_expires_at=timezone.now()-timedelta(minutes=1))
        self.book(quantity=2)
        payload={'booking_id':str(stay.booking_id),'business_id':77,'reconcile':True,
            'payment':{'amount':'60000','currency':'MMK','payment_reference':'CONFLICT-HR','provider':'aya','status':'success'},
            'aya':{'status_code':'00'}}
        response=self.client.post(self.base+'payments/core-success/',payload,format='json',HTTP_X_BOOKING_ADMIN_KEY='hourly-key')
        self.assertEqual(response.status_code,400,response.data)
        self.assertFalse(stay.booking.payments.exists())

    def test_wrong_methods_and_missing_public_hotel_do_not_raise_500(self):
        self.assertEqual(self.post(f'packages/{self.package.pk}/',{}).status_code,405)
        self.assertEqual(self.client.delete(self.base+'packages/',**self.headers).status_code,405)
        self.assertEqual(self.client.post('/api/v1/public/hourly/bookings/',dict(self.payload,hotel_id=99999),format='json').status_code,404)

    def test_notifications_and_revenue_are_hourly_only(self):
        stay=self.book()
        self.post(f'bookings/{stay.booking_id}/payments/',{'amount':30000})
        response=self.client.get(self.base+'notifications/?unread=true',**self.headers)
        self.assertEqual(response.status_code,200,response.data)
        self.assertEqual(response.data['count'],2)
        response=self.post('notifications/',{})
        self.assertEqual(response.data['data']['updated_count'],2)
        response=self.client.get(self.base+'revenue/',**self.headers)
        self.assertEqual(response.data['data']['currencies'][0]['net_collection'],30000)
        self.assertEqual(self.client.get(self.base+'notifications/?unread=true',**self.headers).data['count'],0)

    def test_shared_maintenance_block_respects_hourly_commitments(self):
        from booking.models import PhysicalRoomBlock
        self.book(physical_room_ids=[self.rooms[0].pk])
        with self.assertRaises(ValidationError):
            PhysicalRoomBlock.objects.create(physical_room=self.rooms[0],start_date=self.day,end_date=self.day)
        PhysicalRoomBlock.objects.create(physical_room=self.rooms[1],start_date=self.day,end_date=self.day)
        self.assertEqual(self.post('estimate/',self.payload).status_code,400)

    def test_public_poll_persists_expiry_without_beat_and_offset_is_required(self):
        stay=self.book()
        Booking.objects.filter(pk=stay.booking_id).update(hold_expires_at=timezone.now()-timedelta(seconds=1))
        response=self.client.get(f'/api/v1/public/hourly/bookings/{stay.booking.public_token}/')
        self.assertEqual(response.data['data']['status'],'expired',response.data)
        response=self.post('estimate/',dict(self.payload,start_at=self.start.replace(tzinfo=None).isoformat()))
        self.assertEqual(response.status_code,400,response.data)

    def test_editing_overnight_booking_does_not_count_itself_twice(self):
        self.book(start_at=self.start.replace(hour=14).isoformat())
        booking,br=self.overnight()
        assert_overnight_capacity(self.room_type,self.day,self.day+timedelta(days=1),1,'pms',exclude_booking_id=booking.pk)


    def test_zero_cleaning_checkout_releases_room_immediately_without_ready(self):
        self.package.cleaning_minutes=0
        self.package.save()
        stay=self.book(physical_room_ids=[self.rooms[0].pk])
        response=self.post(f'bookings/{stay.booking_id}/payments/',{'amount':30000})
        self.assertEqual(response.data['data']['status'],'confirmed',response.data)
        self.rooms[0].refresh_from_db()
        self.assertEqual(self.rooms[0].status,'vacant') # Payment does not check in.
        now=self.start+timedelta(minutes=1)
        with patch('booking.hourly_views.timezone.now',return_value=now):
            self.assertEqual(self.post(f'bookings/{stay.booking_id}/check-in/',{}).status_code,200)
            self.package.cleaning_minutes=30
            self.package.save() # Existing reservation keeps its zero-minute snapshot.
            response=self.post(f'bookings/{stay.booking_id}/check-out/',{})
            self.assertEqual(response.status_code,200,response.data)
            self.rooms[0].refresh_from_db()
            self.assertEqual(self.rooms[0].status,'vacant')
            stay.refresh_from_db()
            self.assertEqual(stay.blocked_until,now)
            from booking.hourly_services import available_rooms
            available,unassigned=available_rooms(self.room_type,now,now+timedelta(hours=1))
            self.assertIn(self.rooms[0].pk,[r.pk for r in available])


    def test_rate_currency_is_required_on_creation_and_used_for_estimate(self):
        self.rate.delete()
        path=f'packages/{self.package.pk}/hourly-rates/'
        payload={'available_24_hours':True,'prices':[{'hours':n,'price':20000} for n in range(3,7)]}
        self.assertEqual(self.post(path,payload).status_code,400)
        response=self.post(path,dict(payload,currency='MMK'))
        self.assertEqual(response.status_code,201,response.data)
        self.assertEqual(response.data['data']['currency'],'MMK')
        response=self.post('estimate/',dict(self.payload,hourly_rate_id=response.data['data']['id']))
        self.assertEqual(response.status_code,200,response.data)
        self.assertEqual(response.data['data']['currency'],'MMK')
        self.assertEqual(response.data['data']['grand_total'],20000)


    def test_count_mode_setup_public_booking_and_payment_do_not_change_ota_inventory(self):
        from booking.models import DailyInventory
        self.hotel.inventory_mode='room_type_count';self.hotel.save()
        self.assertEqual(self.post('packages/',{}).status_code,201)
        HourlyRoom.objects.filter(physical_room__hotel=self.hotel).update(is_active=False)
        self.assertEqual(self.post('rooms/',{'physical_room_ids':[r.pk for r in self.rooms]}).status_code,201)
        row=DailyInventory.objects.create(room_type=self.room_type,stay_date=self.day,total_rooms=10,held_rooms=2,reserved_rooms=3)
        response=self.client.get(f'/api/v1/public/hourly/hotels/{self.hotel.pk}/packages/')
        self.assertEqual(response.status_code,200,response.data)
        response=self.client.post('/api/v1/public/hourly/estimate/',self.payload,format='json')
        self.assertEqual(response.status_code,200,response.data)
        response=self.client.post('/api/v1/public/hourly/bookings/',self.payload,format='json')
        self.assertEqual(response.status_code,201,response.data)
        bid=response.data['data']['id']
        booking=Booking.objects.get(pk=bid)
        self.assertEqual(booking.inventory_mode,'physical_room')
        self.assertEqual(booking.source,'hourly')
        self.assertEqual(self.post(f'bookings/{bid}/payments/',{'amount':30000}).status_code,200)
        self.assertEqual(self.post(f'bookings/{bid}/cancel/',{}).status_code,200)
        row.refresh_from_db()
        self.assertEqual((row.total_rooms,row.held_rooms,row.reserved_rooms),(10,2,3))
        self.hotel.refresh_from_db()
        self.assertEqual(self.hotel.inventory_mode,'room_type_count')

    def test_count_allotment_does_not_block_hourly_but_pms_physical_assignment_does(self):
        self.hotel.inventory_mode='room_type_count';self.hotel.save()
        booking,br=self.overnight(quantity=10)
        booking.source='ota';booking.inventory_mode='room_type_count';booking.save()
        data=dict(self.payload,quantity=2,start_at=self.start.replace(hour=14).isoformat())
        self.assertEqual(self.post('estimate/',data).status_code,200)
        pms,pms_room=self.overnight()
        RoomAssignment.objects.create(booking_room=pms_room,physical_room=self.rooms[0])
        self.assertEqual(self.post('estimate/',data).status_code,400)


    def test_duration_prices_must_continue_from_minimum_through_six(self):
        self.rate.delete()
        path=f'packages/{self.package.pk}/hourly-rates/'
        for minimum in range(1,7):
            payload={'currency':'MMK','available_24_hours':True,
                'prices':[{'hours':n,'price':n*10000} for n in range(minimum,7)]}
            response=self.post(path,payload)
            self.assertEqual(response.status_code,201,response.data)
            rate_id=response.data['data']['id']
            self.assertEqual([p['hours'] for p in response.data['data']['prices']],list(range(minimum,7)))
            for invalid in [[3,6],[4,6],[3,4,5],[1,2,3,4,5]]:
                prices=[{'hours':n,'price':n*10000} for n in invalid]
                response=self.client.patch(self.base+path+f'{rate_id}/',{'prices':prices},format='json',**self.headers)
                self.assertEqual(response.status_code,400,response.data)
            HourlyRate.objects.get(pk=rate_id).delete()
        for invalid in [[3,6],[4,6],[3,4,5],[1,2,3,4,5]]:
            response=self.post(path,{'currency':'MMK','available_24_hours':True,
                'prices':[{'hours':n,'price':n*10000} for n in invalid]})
            self.assertEqual(response.status_code,400,response.data)


    def test_room_type_selection_excludes_other_packages_and_preserves_selection(self):
        other_package=self.hotel.hourly_packages.exclude(pk=self.package.pk).first()
        other_type=RoomType.objects.create(hotel=self.hotel,core_room_type_id=8,name='Other package room')
        HourlyPackageRoomType.objects.create(package=other_package,room_type=other_type)
        free_type=RoomType.objects.create(hotel=self.hotel,core_room_type_id=9,name='Unassigned',booking_enabled=False)
        RoomType.objects.create(hotel=self.hotel,core_room_type_id=10,name='Inactive',core_active=False)
        other_hotel=Hotel.objects.create(core_business_id=88,name='Other hotel')
        RoomType.objects.create(hotel=other_hotel,core_room_type_id=11,name='Foreign room')
        url=self.base+f'room-types/?package_id={self.package.pk}'
        response=self.client.get(url,**self.headers)
        self.assertEqual(response.status_code,200,response.data)
        rows={r['id']:r for r in response.data['data']}
        self.assertEqual(set(rows),{self.room_type.pk,free_type.pk})
        self.assertTrue(rows[self.room_type.pk]['is_selected'])
        self.assertFalse(rows[free_type.pk]['is_selected'])
        response=self.client.put(self.base+f'packages/{self.package.pk}/room-types/',
            {'room_type_ids':[self.room_type.pk,free_type.pk]},format='json',**self.headers)
        self.assertEqual(response.status_code,200,response.data)
        self.assertTrue(all(r['is_selected'] for r in self.client.get(url,**self.headers).data['data']))
        self.assertEqual(self.client.get(self.base+'room-types/',**self.headers).status_code,400)
        self.assertEqual(self.client.get(self.base+'room-types/?package_id=bad',**self.headers).status_code,400)
        foreign_package=other_hotel.hourly_packages.first()
        self.assertEqual(self.client.get(self.base+f'room-types/?package_id={foreign_package.pk}',**self.headers).status_code,404)

    def test_physical_room_flags_and_atomic_add_remove_selection(self):
        HourlyRoom.objects.filter(physical_room=self.rooms[1]).update(is_active=False)
        url=self.base+f'rooms/?room_type_id={self.room_type.pk}'
        selection_url=self.base+f'room-selection/?room_type_id={self.room_type.pk}'
        configured=self.client.get(url,**self.headers)
        self.assertEqual([r['id'] for r in configured.data['data']], [self.rooms[0].pk])
        response=self.client.get(selection_url,**self.headers)
        rows={r['id']:r for r in response.data['data']}
        self.assertEqual(set(rows),{r.pk for r in self.rooms})
        self.assertTrue(rows[self.rooms[0].pk]['is_selected'])
        self.assertFalse(rows[self.rooms[1].pk]['is_selected'])
        payload={'selected_room_ids':[self.rooms[1].pk],'deselected_room_ids':[self.rooms[0].pk]}
        response=self.client.put(selection_url,payload,format='json',**self.headers)
        self.assertEqual(response.status_code,200,response.data)
        rows={r['id']:r for r in self.client.get(selection_url,**self.headers).data['data']}
        self.assertFalse(rows[self.rooms[0].pk]['hourly_enabled'])
        self.assertTrue(rows[self.rooms[1].pk]['hourly_enabled'])
        # Configured lists remain enabled-only with and without the type filter.
        self.assertEqual([r['id'] for r in self.client.get(url,**self.headers).data['data']], [self.rooms[1].pk])
        self.assertEqual([r['id'] for r in self.client.get(self.base+'rooms/',**self.headers).data['data']], [self.rooms[1].pk])
        response=self.client.post(url,{'selected_room_ids':[self.rooms[0].pk], 'deselected_room_ids':[self.rooms[1].pk]},format='json',**self.headers)
        self.assertEqual(response.status_code,200,response.data)

    def test_bulk_room_removal_rejects_booked_room_without_partial_additions(self):
        self.book(physical_room_ids=[self.rooms[0].pk])
        HourlyRoom.objects.filter(physical_room=self.rooms[1]).update(is_active=False)
        url=self.base+f'room-selection/?room_type_id={self.room_type.pk}'
        payload={'selected_room_ids':[self.rooms[1].pk],'deselected_room_ids':[self.rooms[0].pk]}
        response=self.client.put(url,payload,format='json',**self.headers)
        self.assertEqual(response.status_code,400,response.data)
        self.assertTrue(HourlyRoom.objects.get(physical_room=self.rooms[0]).is_active)
        self.assertFalse(HourlyRoom.objects.get(physical_room=self.rooms[1]).is_active)
        for payload in [{'selected_room_ids':[self.rooms[0].pk]*2},
            {'selected_room_ids':[self.rooms[0].pk],'deselected_room_ids':[self.rooms[0].pk]},
            {'selected_room_ids':[999999]},{}]:
            self.assertEqual(self.client.put(url,payload,format='json',**self.headers).status_code,400)
        other_type=RoomType.objects.create(hotel=self.hotel,core_room_type_id=55,name='Different type')
        self.assertEqual(self.client.put(self.base+f'room-selection/?room_type_id={other_type.pk}',
            {'selected_room_ids':[self.rooms[0].pk]},format='json',**self.headers).status_code,400)

    def test_room_type_delta_add_remove_retains_unlisted_types_and_flags(self):
        first=RoomType.objects.create(hotel=self.hotel,core_room_type_id=20,name='First')
        second=RoomType.objects.create(hotel=self.hotel,core_room_type_id=21,name='Second')
        HourlyPackageRoomType.objects.create(package=self.package,room_type=first)
        url=self.base+f'room-types/?package_id={self.package.pk}'
        response=self.client.put(url,{'selected_room_type_ids':[second.pk],'deselected_room_type_ids':[first.pk]},format='json',**self.headers)
        self.assertEqual(response.status_code,200,response.data)
        self.assertEqual(set(self.package.room_type_links.values_list('room_type_id',flat=True)),{self.room_type.pk,second.pk})
        flags={r['id']:r['is_selected'] for r in self.client.get(url,**self.headers).data['data']}
        self.assertFalse(flags[first.pk]);self.assertTrue(flags[second.pk]);self.assertTrue(flags[self.room_type.pk])
        response=self.client.post(url,{'selected_room_type_ids':[first.pk]},format='json',**self.headers)
        self.assertEqual(response.status_code,200,response.data)
        response=self.client.patch(self.base+f'packages/{self.package.pk}/room-types/',
            {'deselected_room_type_ids':[first.pk]},format='json',**self.headers)
        self.assertEqual(response.status_code,200,response.data)

    def test_room_type_delta_validation_is_atomic_and_scoped(self):
        free=RoomType.objects.create(hotel=self.hotel,core_room_type_id=20,name='Free')
        other=RoomType.objects.create(hotel=self.hotel,core_room_type_id=21,name='Other package')
        package=self.hotel.hourly_packages.exclude(pk=self.package.pk).first()
        HourlyPackageRoomType.objects.create(package=package,room_type=other)
        url=self.base+f'room-types/?package_id={self.package.pk}'
        for payload in [
            {'selected_room_type_ids':[free.pk],'deselected_room_type_ids':[self.room_type.pk]}, # enabled physical rooms prevent detaching
            {'selected_room_type_ids':[other.pk]},
            {'deselected_room_type_ids':[other.pk]},
            {'selected_room_type_ids':[free.pk,free.pk]},
            {'selected_room_type_ids':[free.pk],'deselected_room_type_ids':[free.pk]},
            {'selected_room_type_ids':[free.pk],'room_type_ids':[]},
            {'selected_room_type_ids':[999999]},
            {'selected_room_type_ids':[]},
        ]:
            self.assertEqual(self.client.put(url,payload,format='json',**self.headers).status_code,400)
            self.assertFalse(self.package.room_type_links.filter(room_type=free).exists())
            self.assertTrue(self.package.room_type_links.filter(room_type=self.room_type).exists())
        other_hotel=Hotel.objects.create(core_business_id=88,name='Other hotel')
        foreign=RoomType.objects.create(hotel=other_hotel,core_room_type_id=22,name='Foreign')
        self.assertEqual(self.client.put(url,{'selected_room_type_ids':[foreign.pk]},format='json',**self.headers).status_code,400)
        self.assertEqual(self.client.put(self.base+f'room-types/?package_id={other_hotel.hourly_packages.first().pk}',
            {'selected_room_type_ids':[free.pk]},format='json',**self.headers).status_code,404)

    def test_room_quantity_groups_package_types_with_zero_rooms_and_unique_counts(self):
        zero=RoomType.objects.create(hotel=self.hotel,core_room_type_id=20,name='Empty type')
        HourlyPackageRoomType.objects.create(package=self.package,room_type=zero)
        unlinked=RoomType.objects.create(hotel=self.hotel,core_room_type_id=21,name='Not in any package')
        room=PhysicalRoom.objects.create(hotel=self.hotel,room_type=unlinked,room_number='X1')
        HourlyRoom.objects.create(physical_room=room)
        confirmed = self.book(quantity=2) # One booking spanning two physical rooms must count once.
        Booking.objects.filter(pk=confirmed.booking_id).update(status='confirmed')
        canceled=self.book(start_at=(self.start+timedelta(days=1)).isoformat())
        Booking.objects.filter(pk=canceled.booking_id).update(status='canceled')
        expired=self.book(start_at=(self.start+timedelta(days=2)).isoformat())
        Booking.objects.filter(pk=expired.booking_id).update(hold_expires_at=timezone.now()-timedelta(minutes=1))
        now=timezone.now()
        for _ in range(2):
            HourlyClosure.objects.create(physical_room=self.rooms[0],start_at=now-timedelta(minutes=1),end_at=now+timedelta(minutes=20))
        HourlyClosure.objects.create(physical_room=self.rooms[1],start_at=now+timedelta(hours=1),end_at=now+timedelta(hours=2))
        response=self.client.get(self.base+'room-quantity/',**self.headers)
        self.assertEqual(response.status_code,200,response.data)
        data=response.data['data']
        self.assertEqual(response.data['count'],2)
        self.assertEqual((data['total_hourly_room_count'],data['total_closed_room_count'],data['total_booking_count']),(2,2,1))
        types={r['id']:r for r in data['room_types']}
        self.assertEqual(set(types),{zero.pk,self.room_type.pk})
        self.assertEqual(types[zero.pk]['rooms'],[])
        self.assertEqual((types[zero.pk]['hourly_room_count'],types[zero.pk]['closed_room_count'],types[zero.pk]['booking_count']),(0,0,0))
        card=types[self.room_type.pk]
        self.assertEqual((card['hourly_room_count'],card['closed_room_count'],card['booking_count']),(2,2,1))
        self.assertEqual({r['id'] for r in card['rooms']},{r.pk for r in self.rooms})
        self.assertTrue(all(r['booking_count']==1 for r in card['rooms']))

    def test_room_quantity_scopes_filters_and_keeps_zero_card_after_room_removal(self):
        HourlyRoom.objects.filter(physical_room__hotel=self.hotel).update(is_active=False)
        url=self.base+f'room-quantity/?package_id={self.package.pk}&room_type_id={self.room_type.pk}'
        response=self.client.get(url,**self.headers)
        self.assertEqual(response.status_code,200,response.data)
        self.assertEqual(response.data['data']['total_hourly_room_count'],0)
        self.assertEqual(len(response.data['data']['room_types']),1)
        other=Hotel.objects.create(core_business_id=88,name='Other')
        foreign=other.hourly_packages.first()
        self.assertEqual(self.client.get(self.base+f'room-quantity/?package_id={foreign.pk}',**self.headers).status_code,404)
        self.assertEqual(self.client.get(self.base+'room-quantity/?package_id=bad',**self.headers).status_code,400)
        self.assertEqual(self.client.get(self.base+'room-quantity/').status_code,403)
        headers=dict(self.headers,HTTP_X_BOOKING_BUSINESS_ID='88')
        self.assertEqual(self.client.get(self.base+'room-quantity/',**headers).data['data']['room_types'],[])
        self.hotel.inventory_mode='room_type_count';self.hotel.save()
        self.assertEqual(self.client.get(url,**self.headers).status_code,200)

    def test_room_quantity_counts_only_display_statuses_including_completed_and_past_confirmed(self):
        stay=self.book()
        Booking.objects.filter(pk=stay.booking_id).update(status='checked_out')
        response=self.client.get(self.base+'room-quantity/',**self.headers)
        self.assertEqual(response.data['data']['total_booking_count'],1)
        stay.start_at=timezone.now()-timedelta(hours=5)
        stay.end_at=timezone.now()-timedelta(hours=2)
        stay.blocked_until=timezone.now()-timedelta(hours=1)
        stay.save()
        Booking.objects.filter(pk=stay.booking_id).update(status='confirmed')
        self.assertEqual(self.client.get(self.base+'room-quantity/',**self.headers).data['data']['total_booking_count'],1)
        Booking.objects.filter(pk=stay.booking_id).update(status='checked_in')
        self.assertEqual(self.client.get(self.base+'room-quantity/',**self.headers).data['data']['total_booking_count'],1)

    def test_room_quantity_excludes_pending_waiting_cancelled_and_expired_at_all_levels(self):
        stay = self.book()
        for status in ['pending_payment', 'waiting_payment', 'canceled', 'expired']:
            Booking.objects.filter(pk=stay.booking_id).update(status=status,
                hold_expires_at=timezone.now() + timedelta(minutes=10))
            response = self.client.get(self.base+'room-quantity/', **self.headers)
            data = response.data['data']
            self.assertEqual(data['total_booking_count'], 0)
            self.assertTrue(all(card['booking_count'] == 0 for card in data['room_types']))
            self.assertTrue(all(room['booking_count'] == 0 for card in data['room_types'] for room in card['rooms']))
