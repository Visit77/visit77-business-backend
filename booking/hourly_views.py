from datetime import timedelta
from django.db import transaction
from django.db.models import Q, Sum
from django.db.models.deletion import ProtectedError
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import serializers
from rest_framework.exceptions import ValidationError, PermissionDenied, MethodNotAllowed
from rest_framework.permissions import AllowAny
from rest_framework.views import APIView as DRFAPIView
from rest_framework.parsers import JSONParser, MultiPartParser, FormParser


class APIView(DRFAPIView):
    parser_classes = [JSONParser]
from booking.models import (Hotel, RoomType, PhysicalRoom, Booking, Payment, HourlyPackage,
    HourlyPackageRoomType, HourlyRate, HourlyRoom, HourlyClosure, HourlyStay)
from booking.permissions import HasBookingAdminKey
from booking.hourly_serializers import PackageSerializer, RateSerializer, ClosureSerializer, EstimateSerializer, StayCreateSerializer, RoomSelectionUpdateSerializer, RoomTypeSelectionUpdateSerializer
from booking.hourly_services import quote, create_stay, stay_payload, live_stays, available_rooms
from booking.hourly_request_data import hourly_request_data
from config.response_formatter import success as formatted_success


def success(data, *, status=200, extra_dict=None):
    return formatted_success(data, status=status, status_code=status, extra_dict=extra_dict)


class AdminHourlyView(APIView):
    permission_classes = [HasBookingAdminKey]
    business_scoped = True

    def hotel(self, request):
        business_id = getattr(request, 'booking_core_business_id', None)
        if not business_id:
            raise PermissionDenied('X-Booking-Business-ID is required.')
        return get_object_or_404(Hotel, core_business_id=business_id, is_active=True)


def list_response(request, data):
    count = len(data)
    if 'limit' in request.query_params or 'offset' in request.query_params:
        try:
            limit = int(request.query_params.get('limit', 20))
            page = int(request.query_params.get('offset', 1))
        except (ValueError, TypeError):
            raise ValidationError('limit and offset must be positive integers.')
        if not 1 <= limit <= 100 or page < 1:
            raise ValidationError('limit must be 1–100 and offset must be at least 1.')
        data = data[(page-1)*limit:page*limit]
        return success(data, extra_dict={'count': count, 'limit': limit, 'offset': page, 'returned_count': len(data)})
    return success(data, extra_dict={'count': count})


class PackagesView(AdminHourlyView):
    def get(self, request, pk=None):
        qs = HourlyPackage.objects.filter(hotel=self.hotel(request))
        if pk is not None:
            return success(PackageSerializer(get_object_or_404(qs, pk=pk)).data)
        return list_response(request, PackageSerializer(qs, many=True).data)

    def post(self, request, pk=None):
        if pk is not None:
            raise MethodNotAllowed(request.method)
        hotel = self.hotel(request)
        package = HourlyPackage.objects.create(hotel=hotel)
        return success(PackageSerializer(package).data, status=201)

    @transaction.atomic
    def patch(self, request, pk=None):
        if pk is None:
            raise MethodNotAllowed(request.method)
        package = get_object_or_404(HourlyPackage.objects.select_for_update(), pk=pk, hotel=self.hotel(request))
        serializer = PackageSerializer(package, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return success(serializer.data)

    @transaction.atomic
    def delete(self, request, pk=None):
        if pk is None:
            raise MethodNotAllowed(request.method)
        package = get_object_or_404(HourlyPackage.objects.select_for_update(), pk=pk, hotel=self.hotel(request))
        if package.room_type_links.exists() or package.rates.exists():
            raise ValidationError('Only empty packages can be deleted. Remove all room types and day/night/hourly rates first.')
        if package.stays.exists():
            raise ValidationError('Package has bookings. Set is_active=false instead.')
        if HourlyRoom.objects.filter(physical_room__room_type__hourly_package_link__package=package, is_active=True).exists():
            raise ValidationError('Remove hourly rooms before deleting this package.')
        package.delete()
        return success({'deleted': True})


class RoomTypesView(AdminHourlyView):
    def get(self, request):
        hotel = self.hotel(request)
        package_id = serializers.IntegerField(min_value=1).run_validation(request.query_params.get('package_id'))
        package = get_object_or_404(HourlyPackage, pk=package_id, hotel=hotel)
        selected_ids = set(package.room_type_links.values_list('room_type_id', flat=True))
        rooms = RoomType.objects.filter(hotel=hotel, core_active=True).filter(
            Q(hourly_package_link__isnull=True) | Q(hourly_package_link__package=package)
        ).order_by('name', 'id')
        return list_response(request, [{'id': room.pk, 'core_room_type_id': room.core_room_type_id,
            'name': room.name, 'cover_image_url': room.cover_image_url,
            'is_selected': room.pk in selected_ids} for room in rooms])


    def put(self, request):
        package_id = serializers.IntegerField(min_value=1).run_validation(request.query_params.get('package_id'))
        if not any(key in request.data for key in ['selected_room_type_ids', 'deselected_room_type_ids']):
            raise ValidationError('Provide selected_room_type_ids or deselected_room_type_ids.')
        return PackageRoomTypesView().put(request, pk=package_id)

    post = put
    patch = put


class PackageRoomTypesView(AdminHourlyView):
    def get(self, request, pk):
        p = get_object_or_404(HourlyPackage, pk=pk, hotel=self.hotel(request))
        return success(PackageSerializer(p).data['room_types'])

    @transaction.atomic
    def put(self, request, pk):
        hotel = self.hotel(request)
        Hotel.objects.select_for_update().get(pk=hotel.pk)
        p = get_object_or_404(HourlyPackage.objects.select_for_update(), pk=pk, hotel=hotel)
        delta = any(key in request.data for key in ['selected_room_type_ids', 'deselected_room_type_ids'])
        if delta:
            serializer = RoomTypeSelectionUpdateSerializer(data=request.data)
            serializer.is_valid(raise_exception=True)
            ids = serializer.validated_data['selected_room_type_ids']
            deselected = serializer.validated_data['deselected_room_type_ids']
            if RoomType.objects.filter(pk__in=ids+deselected, hotel=hotel).count() != len(ids)+len(deselected):
                raise ValidationError('Every room type must belong to this hotel.')
            if HourlyPackageRoomType.objects.filter(room_type_id__in=deselected).exclude(package=p).exists():
                raise ValidationError('Cannot remove a room type belonging to another package.')
            removed = p.room_type_links.filter(room_type_id__in=deselected)
        else:
            field = serializers.ListField(child=serializers.IntegerField(min_value=1), allow_empty=True)
            ids = field.run_validation(request.data.get('room_type_ids'))
            removed = p.room_type_links.exclude(room_type_id__in=ids)
        if len(ids) != len(set(ids)) or RoomType.objects.filter(pk__in=ids, hotel=hotel, core_active=True).count() != len(ids):
            raise ValidationError('Selected room types must be unique, active, and belong to this hotel.')
        if HourlyPackageRoomType.objects.filter(room_type_id__in=ids).exclude(package=p).exists():
            raise ValidationError('A room type can belong to only one hourly package.')
        if HourlyRoom.objects.filter(physical_room__room_type_id__in=removed.values('room_type_id'), is_active=True).exists():
            raise ValidationError('Remove enabled hourly rooms before removing their room type.')
        removed.delete()
        for room_type_id in ids:
            HourlyPackageRoomType.objects.get_or_create(package=p, room_type_id=room_type_id)
        if delta:
            return success({'selected_room_type_ids': ids, 'deselected_room_type_ids': deselected})
        return success(PackageSerializer(p).data['room_types'])

    patch = put


class RatesView(AdminHourlyView):
    def setup_rate(self, request, pk, kind, rate_id=None, lock=False):
        packages = HourlyPackage.objects.select_for_update() if lock else HourlyPackage.objects.all()
        package = get_object_or_404(packages, pk=pk, hotel=self.hotel(request))
        qs = package.rates.filter(kind=kind)
        rate = get_object_or_404(qs, pk=rate_id) if rate_id else qs.first() if kind != 'hourly' else None
        return package, qs, rate

    def get(self, request, pk, kind, rate_id=None):
        package, qs, rate = self.setup_rate(request, pk, kind, rate_id)
        return success(RateSerializer(rate).data if rate else RateSerializer(qs, many=True).data)

    @transaction.atomic
    def post(self, request, pk, kind, rate_id=None):
        if rate_id is not None:
            raise MethodNotAllowed(request.method)
        package, qs, rate = self.setup_rate(request, pk, kind, rate_id, lock=True)
        if kind != 'hourly' and rate:
            raise ValidationError('Rate already exists. Use PATCH to update it.')
        return self.save_rate(request, package, kind, None)

    def save_rate(self, request, package, kind, rate):
        serializer = RateSerializer(rate, data=request.data, partial=rate is not None,
            context={'package': package, 'kind': kind})
        serializer.is_valid(raise_exception=True)
        serializer.save(package=package, kind=kind)
        return success(serializer.data, status=200 if rate else 201)

    @transaction.atomic
    def patch(self, request, pk, kind, rate_id=None):
        if kind == 'hourly' and rate_id is None:
            raise ValidationError('Select the hourly rate ID to update.')
        package, qs, rate = self.setup_rate(request, pk, kind, rate_id, lock=True)
        if not rate:
            raise ValidationError('Rate does not exist. Use POST first.')
        return self.save_rate(request, package, kind, rate)

    @transaction.atomic
    def delete(self, request, pk, kind, rate_id=None):
        if kind == 'hourly' and rate_id is None:
            raise ValidationError('Select the hourly rate ID to delete.')
        package, qs, rate = self.setup_rate(request, pk, kind, rate_id, lock=True)
        if not rate:
            raise ValidationError('Rate does not exist.')
        if rate.stays.exists():
            raise ValidationError('A rate used by bookings cannot be deleted. Edit it or deactivate its package.')
        rate.delete()
        return success({'deleted': True})


class RoomsView(AdminHourlyView):
    def get(self, request, pk=None):
        hotel = self.hotel(request)
        rooms = PhysicalRoom.objects.filter(hotel=hotel, is_active=True).select_related('room_type')
        room_type_id = request.query_params.get('room_type_id')
        if room_type_id is not None:
            room_type_id = serializers.IntegerField(min_value=1).run_validation(room_type_id)
            get_object_or_404(RoomType, pk=room_type_id, hotel=hotel)
            rooms = rooms.filter(room_type_id=room_type_id)
        if request.resolver_match.url_name != 'hourly-room-selection':
            rooms = rooms.filter(hourly_config__is_active=True, room_type__hourly_package_link__package__hotel=hotel)
        enabled_ids = set(HourlyRoom.objects.filter(physical_room__in=rooms, is_active=True).values_list('physical_room_id', flat=True))
        now = timezone.now()
        closed = set(HourlyClosure.objects.filter(physical_room__in=rooms, is_active=True, start_at__lte=now).filter(
            Q(end_at__isnull=True) | Q(end_at__gt=now)).values_list('physical_room_id', flat=True))
        rows = [{'id': r.pk, 'room_number': r.room_number, 'room_type_id': r.room_type_id,
            'room_type_name': r.room_type.name, 'floor': r.floor, 'building': r.building, 'status': r.status,
            'hourly_enabled': r.pk in enabled_ids, 'is_selected': r.pk in enabled_ids,
            'is_closed': r.pk in closed} for r in rooms]
        if request.resolver_match.url_name == 'hourly-room-selection':
            from booking.hourly_room_eligibility import selection_eligibility
            eligibility = selection_eligibility(rooms, hotel)
            for row in rows:
                row.update(eligibility[row['id']])
        if 'is_selected' in request.query_params:
            selected = serializers.BooleanField().run_validation(request.query_params['is_selected'])
            rows = [row for row in rows if row['is_selected'] == selected]
        from booking.hourly_closures import closure_statuses
        statuses = closure_statuses(list(rooms), hotel)
        for row in rows:
            row.update(statuses[row['id']])
        reopen_only = serializers.BooleanField().run_validation(request.query_params.get('reopen', False))
        close_only = serializers.BooleanField().run_validation(request.query_params.get('close', False))
        if reopen_only and close_only:
            raise ValidationError('Use close=true or reopen=true, not both.')
        if reopen_only:
            rows = [row for row in rows if row['has_close_condition']]
        elif close_only:
            rows = [row for row in rows if not row['has_close_condition']]
        if pk is not None:
            get_object_or_404(rooms.filter(pk__in=[row['id'] for row in rows]), pk=pk)
            return success(next(row for row in rows if row['id'] == pk))
        return list_response(request, rows)

    @transaction.atomic
    def post(self, request, pk=None):
        if pk is not None:
            raise MethodNotAllowed(request.method)
        if 'selected_room_ids' in request.data or 'deselected_room_ids' in request.data:
            return self.put(request)
        hotel = self.hotel(request)
        Hotel.objects.select_for_update().get(pk=hotel.pk)
        ids = serializers.ListField(child=serializers.IntegerField(min_value=1), allow_empty=False).run_validation(request.data.get('physical_room_ids'))
        rooms = list(PhysicalRoom.objects.select_for_update().filter(pk__in=ids, hotel=hotel, is_active=True,
            room_type__hourly_package_link__package__hotel=hotel))
        if len(rooms) != len(set(ids)) or len(set(ids)) != len(ids):
            raise ValidationError('Select unique physical rooms whose room types belong to hourly packages.')
        from booking.hourly_room_eligibility import validate_new_selections
        validate_new_selections(rooms, hotel)
        for room in rooms:
            HourlyRoom.objects.update_or_create(physical_room=room, defaults={'is_active': True})
        return success({'physical_room_ids': ids}, status=201)

    @transaction.atomic
    def put(self, request, pk=None):
        if pk is not None:
            raise MethodNotAllowed(request.method)
        hotel = self.hotel(request)
        Hotel.objects.select_for_update().get(pk=hotel.pk)
        serializer = RoomSelectionUpdateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        selected = serializer.validated_data['selected_room_ids']
        deselected = serializer.validated_data['deselected_room_ids']
        ids = selected + deselected
        qs = PhysicalRoom.objects.select_for_update().filter(pk__in=ids, hotel=hotel)
        if 'room_type_id' in request.query_params:
            room_type_id = serializers.IntegerField(min_value=1).run_validation(request.query_params['room_type_id'])
            get_object_or_404(RoomType, pk=room_type_id, hotel=hotel)
            qs = qs.filter(room_type_id=room_type_id)
        rooms = list(qs.order_by('id'))
        if len(rooms) != len(ids):
            raise ValidationError('All room IDs must belong to this hotel and the selected room type.')
        eligible_count = PhysicalRoom.objects.filter(pk__in=selected, is_active=True,
            room_type__hourly_package_link__package__hotel=hotel).count()
        if eligible_count != len(selected):
            raise ValidationError('Select active physical rooms whose room types belong to hourly packages.')
        from booking.hourly_room_eligibility import validate_new_selections
        validate_new_selections([room for room in rooms if room.pk in selected], hotel)
        conflicts = live_stays().filter(reservations__physical_room_id__in=deselected).filter(
            Q(blocked_until__gt=timezone.now()) | Q(booking__status='checked_in'))
        if conflicts.exists():
            raise ValidationError('A room being removed has an active booking or cleaning buffer. No changes were saved.')
        for room_id in selected:
            HourlyRoom.objects.update_or_create(physical_room_id=room_id, defaults={'is_active': True})
        HourlyRoom.objects.filter(physical_room_id__in=deselected).update(is_active=False)
        return success({'selected_room_ids': selected, 'deselected_room_ids': deselected})

    @transaction.atomic
    def delete(self, request, pk=None):
        if pk is None:
            raise MethodNotAllowed(request.method)
        hotel = self.hotel(request)
        room = get_object_or_404(PhysicalRoom.objects.select_for_update(), pk=pk, hotel=hotel)
        if live_stays().filter(reservations__physical_room=room).filter(Q(blocked_until__gt=timezone.now()) | Q(booking__status='checked_in')).exists():
            raise ValidationError('Room has an active booking or cleaning buffer.')
        HourlyRoom.objects.filter(physical_room=room).update(is_active=False)
        return success({'removed': True})


class RoomReadyView(AdminHourlyView):
    @transaction.atomic
    def post(self, request, pk):
        room = get_object_or_404(PhysicalRoom.objects.select_for_update(), pk=pk, hotel=self.hotel(request), hourly_config__is_active=True)
        if room.status != 'cleaning':
            raise ValidationError('Only a room being cleaned can be marked ready.')
        room.status = 'vacant'
        room.save(update_fields=['status'])
        return success({'id': room.pk, 'status': room.status})


class ClosuresView(AdminHourlyView):
    def get(self, request, pk=None):
        qs = HourlyClosure.objects.filter(physical_room__hotel=self.hotel(request))
        if pk is not None:
            return success(ClosureSerializer(get_object_or_404(qs, pk=pk)).data)
        return list_response(request, ClosureSerializer(qs, many=True).data)

    @transaction.atomic
    def write(self, request, pk=None):
        hotel = self.hotel(request)
        old = get_object_or_404(HourlyClosure, pk=pk, physical_room__hotel=hotel) if pk else None
        serializer = ClosureSerializer(old, data=request.data, partial=old is not None, context={'hotel': hotel})
        serializer.is_valid(raise_exception=True)
        attrs = serializer.validated_data
        room = attrs.get('physical_room', old.physical_room if old else None)
        PhysicalRoom.objects.select_for_update().get(pk=room.pk)
        start = attrs['start_at']
        end = attrs.get('end_at', old.end_at if old else None)
        conflicts = live_stays().filter(reservations__physical_room=room, blocked_until__gt=start)
        if end:
            conflicts = conflicts.filter(start_at__lt=end)
        if attrs.get('is_active', old.is_active if old else True) and conflicts.exists():
            raise ValidationError({'conflicting_booking_ids': [str(s.booking_id) for s in conflicts]})
        if attrs.get('is_active', old.is_active if old else True):
            existing = HourlyClosure.objects.filter(physical_room=room, is_active=True).filter(
                Q(end_at__isnull=True) | Q(end_at__gt=timezone.now()))
            if old:
                existing = existing.exclude(pk=old.pk)
            if existing.exists():
                raise ValidationError('A room can have only one close condition. Reopen it first.')
        serializer.save()
        return success(serializer.data, status=200 if old else 201)

    def post(self, request, pk=None):
        if pk is not None:
            raise MethodNotAllowed(request.method)
        if any(key in request.data for key in ('closure_mode', 'physical_room_ids', 'close_all', 'room_type_id')):
            from booking.hourly_closures import close_selection
            return success(close_selection(self.hotel(request), request.data), status=201)
        return self.write(request)

    def patch(self, request, pk=None):
        if pk is None:
            raise MethodNotAllowed(request.method)
        return self.write(request, pk)

    def delete(self, request, pk=None):
        if pk is None:
            raise MethodNotAllowed(request.method)
        closure = get_object_or_404(HourlyClosure, pk=pk, physical_room__hotel=self.hotel(request))
        closure.is_active = False
        closure.save(update_fields=['is_active'])
        return success({'reopened': True})


class AdminEstimateView(AdminHourlyView):
    parser_classes = [JSONParser, MultiPartParser, FormParser]

    def post(self, request, pk=None):
        if pk is not None:
            raise MethodNotAllowed(request.method)
        data = hourly_request_data(request)
        hotel = self.hotel(request)
        data['hotel_id'] = hotel.pk
        data['core_business_id'] = hotel.core_business_id
        serializer = EstimateSerializer(data=data)
        serializer.is_valid(raise_exception=True)
        return success(quote(serializer.validated_data)[0])

    def get(self, request):
        return self.post(request_with_data(request, request.query_params.dict()))


def request_with_data(request, data):
    # GET uses the same validated inputs as estimate; no mutation of DRF's request.
    class Proxy:
        pass
    proxy = Proxy()
    proxy.data = data
    proxy.booking_core_business_id = getattr(request, 'booking_core_business_id', None)
    return proxy


class PublicEstimateView(APIView):
    parser_classes = [JSONParser, MultiPartParser, FormParser]
    permission_classes = [AllowAny]

    def post(self, request):
        serializer = EstimateSerializer(data=hourly_request_data(request))
        serializer.is_valid(raise_exception=True)
        if 'physical_room_ids' in serializer.validated_data or any(
            row.get('physical_room_ids') for row in serializer.validated_data.get('rooms', [])):
            raise ValidationError('Physical room selection is available to hotel admins only.')
        require_public_hotel(serializer.validated_data['hotel_id'])
        payload = quote(serializer.validated_data)[0]
        payload['can_create_booking'] = True
        return success(payload)

    def get(self, request):
        return self.post(request_with_data(request, request.query_params.dict()))


class PublicPackagesView(APIView):
    permission_classes = [AllowAny]

    def get(self, request, hotel_id):
        hotel = require_public_hotel(hotel_id)
        qs = hotel.hourly_packages.filter(is_active=True)
        return list_response(request, PackageSerializer(qs, many=True).data)


class BookingsView(AdminHourlyView):
    parser_classes = [JSONParser, MultiPartParser, FormParser]

    def get(self, request, pk=None):
        qs = HourlyStay.objects.filter(booking__hotel=self.hotel(request)).select_related('booking', 'room_type').prefetch_related('booking__guests__identity_documents')
        if pk:
            return success(stay_payload(get_object_or_404(qs, booking_id=pk), include_invoices=True))
        search = request.query_params.get('search', '').strip()
        if search:
            qs = qs.filter(Q(booking__booking_code__icontains=search) | Q(booking__contact_name__icontains=search) |
                Q(booking__contact_phone__icontains=search) | Q(booking__contact_email__icontains=search) |
                Q(booking__guests__name__icontains=search) | Q(booking__guests__phone__icontains=search) |
                Q(booking__guests__email__icontains=search))
        if request.query_params.get('status'):
            qs = qs.filter(booking__status=request.query_params['status'])
        from django.db.models.functions import TruncDate
        from zoneinfo import ZoneInfo
        qs = qs.annotate(local_stay_date=TruncDate('start_at', tzinfo=ZoneInfo(self.hotel(request).timezone)))
        for key, lookup in [('date_from', 'local_stay_date__gte'), ('date_to', 'local_stay_date__lte')]:
            if request.query_params.get(key):
                day = serializers.DateField().run_validation(request.query_params[key])
                qs = qs.filter(**{lookup: day})
        return list_response(request, [stay_payload(s) for s in qs.distinct()])

    def post(self, request, pk=None):
        if pk is not None:
            raise MethodNotAllowed(request.method)
        data = hourly_request_data(request)
        hotel = self.hotel(request)
        data['hotel_id'] = hotel.pk
        data['core_business_id'] = hotel.core_business_id
        serializer = StayCreateSerializer(data=data)
        serializer.is_valid(raise_exception=True)
        key = request.headers.get('Idempotency-Key')
        if key and len(key) > 128:
            raise ValidationError('Idempotency-Key is too long.')
        stay, created = create_stay(serializer.validated_data, key)
        return success(stay_payload(stay, include_invoices=True), status=201 if created else 200)


class PublicBookingsView(APIView):
    parser_classes = [JSONParser, MultiPartParser, FormParser]
    permission_classes = [AllowAny]

    def get(self, request, public_token):
        return success(stay_payload(get_object_or_404(HourlyStay.objects.select_related('booking', 'room_type'),
            booking__public_token=public_token), public=True, include_invoices=True))

    def post(self, request, public_token=None):
        if public_token is not None:
            raise MethodNotAllowed(request.method)
        serializer = StayCreateSerializer(data=hourly_request_data(request))
        serializer.is_valid(raise_exception=True)
        if serializer.validated_data.get('physical_room_ids') or any(
            row.get('physical_room_ids') for row in serializer.validated_data.get('rooms', [])):
            raise ValidationError('Physical room selection is available to hotel admins only.')
        key = request.headers.get('Idempotency-Key')
        if key and len(key) > 128:
            raise ValidationError('Idempotency-Key is too long.')
        require_public_hotel(serializer.validated_data['hotel_id'])
        stay, created = create_stay(serializer.validated_data, key)
        return success(stay_payload(stay, public=True, include_invoices=True), status=201 if created else 200)


class BookingActionView(AdminHourlyView):
    @transaction.atomic
    def post(self, request, pk, operation):
        booking = get_object_or_404(Booking.objects.select_for_update(), pk=pk, hotel=self.hotel(request), source='hourly')
        stay = booking.hourly_stay
        rooms = list(PhysicalRoom.objects.select_for_update().filter(hourly_reservations__stay=stay).order_by('id'))
        if operation == 'cancel':
            from booking.services import cancel_booking
            booking = cancel_booking(booking)
        elif operation == 'check-in':
            if booking.status != 'confirmed' or not stay.start_at <= timezone.now() < stay.end_at:
                raise ValidationError('Check-in requires a confirmed booking inside its stay period.')
            if any(r.status != 'vacant' for r in rooms):
                raise ValidationError('Assigned rooms must be vacant and ready before check-in.')
            booking.status = 'checked_in'
            booking.checked_in_at = timezone.now()
            booking.save(update_fields=['status', 'checked_in_at', 'updated_at'])
            PhysicalRoom.objects.filter(pk__in=[r.pk for r in rooms]).update(status='occupied')
        elif operation == 'check-out':
            if booking.status != 'checked_in' or booking.amount_paid < booking.grand_total:
                raise ValidationError('Check-out requires a checked-in booking with no outstanding balance.')
            booking.status = 'checked_out'
            booking.save(update_fields=['status', 'updated_at'])
            cleaning_minutes = int(stay.rate_snapshot['cleaning_minutes'])
            stay.blocked_until = timezone.now() + timedelta(minutes=cleaning_minutes)
            stay.save(update_fields=['blocked_until'])
            room_status = 'cleaning' if cleaning_minutes else 'vacant'
            PhysicalRoom.objects.filter(pk__in=[r.pk for r in rooms]).update(status=room_status)
        elif operation == 'payments':
            from booking.services import record_payment
            provider = serializers.ChoiceField(choices=['cash', 'mmqr', 'other']).run_validation(request.data.get('provider', 'cash'))
            amount = serializers.DecimalField(max_digits=14, decimal_places=2, min_value=1).run_validation(request.data.get('amount'))
            if booking.status not in ['pending_payment', 'waiting_payment', 'confirmed', 'checked_in']:
                raise ValidationError('This booking cannot accept payments.')
            record_payment(booking, {'amount': amount, 'provider': provider, 'status': Payment.Status.PAID,
                'provider_reference': request.data.get('provider_reference', '')}, auto_assign=False)
        if operation in ['check-in', 'check-out']:
            from booking.hourly_services import notify
            notify(booking, operation.replace('-', '_'))
        stay.booking.refresh_from_db()
        return success(stay_payload(stay))


class PublicCancelView(APIView):
    permission_classes = [AllowAny]

    @transaction.atomic
    def post(self, request, public_token):
        booking = get_object_or_404(Booking.objects.select_for_update(), public_token=public_token, source='hourly')
        from booking.services import cancel_booking
        cancel_booking(booking)
        booking.refresh_from_db()
        return success(stay_payload(booking.hourly_stay, public=True, include_invoices=True))


class RevenueView(AdminHourlyView):
    def get(self, request):
        qs = Booking.objects.filter(hotel=self.hotel(request), source='hourly')
        from django.db.models.functions import TruncDate
        from zoneinfo import ZoneInfo
        qs = qs.annotate(local_stay_date=TruncDate('hourly_stay__start_at', tzinfo=ZoneInfo(self.hotel(request).timezone)))
        for key, lookup in [('date_from', 'local_stay_date__gte'), ('date_to', 'local_stay_date__lte')]:
            if request.query_params.get(key):
                qs = qs.filter(**{lookup: serializers.DateField().run_validation(request.query_params[key])})
        paid = Payment.objects.filter(booking__in=qs, status__in=['paid', 'partially_refunded', 'refunded'])
        rows = paid.values('currency').annotate(collection=Sum('amount'), refunded=Sum('refunded_amount'))
        return success({'booking_count': qs.count(), 'currencies': [dict(x, net_collection=x['collection']-x['refunded']) for x in rows]})


class PublicPaymentView(APIView):
    permission_classes = [AllowAny]

    def post(self, request, public_token):
        stay = get_object_or_404(HourlyStay, booking__public_token=public_token)
        payment_deadline = stay.end_at if stay.rate_snapshot.get('rate_type') == 'day' else stay.start_at
        if payment_deadline <= timezone.now() or (stay.booking.hold_expires_at and stay.booking.hold_expires_at <= timezone.now()):
            raise ValidationError('The hourly booking payment hold has expired.')
        from booking.views import PublicAYAPaymentView
        response = PublicAYAPaymentView().post(request, public_token)
        stay.booking.refresh_from_db()
        return success({'booking': stay_payload(stay, public=True, include_invoices=True), 'checkout': response.data['data']['checkout']})


class NotificationsView(AdminHourlyView):
    def get(self, request, pk=None):
        from booking.models import HourlyNotification
        qs = HourlyNotification.objects.filter(booking__hotel=self.hotel(request), event='new_booking',
            booking__status__in=['confirmed', 'checked_in', 'checked_out'], is_deleted=False).select_related('booking')
        if request.query_params.get('unread') == 'true':
            qs = qs.filter(read_at__isnull=True)
        if pk:
            qs = qs.filter(pk=pk)
            get_object_or_404(qs, pk=pk)
        return list_response(request, [{'id': n.pk, 'booking_id': str(n.booking_id), 'booking_code': n.booking.booking_code,
            'event': n.event, 'contact_name': n.booking.contact_name, 'created_at': n.created_at, 'read_at': n.read_at} for n in qs])

    def post(self, request, pk=None):
        from booking.models import HourlyNotification
        qs = HourlyNotification.objects.filter(booking__hotel=self.hotel(request), event='new_booking',
            booking__status__in=['confirmed', 'checked_in', 'checked_out'], read_at__isnull=True, is_deleted=False)
        if pk:
            get_object_or_404(HourlyNotification, pk=pk, booking__hotel=self.hotel(request), is_deleted=False)
            qs = qs.filter(pk=pk)
        return success({'updated_count': qs.update(read_at=timezone.now())})

    def delete(self, request, pk=None):
        if pk is None:
            raise MethodNotAllowed(request.method)
        from booking.hourly_list_views import HourlyNotificationStateView
        return HourlyNotificationStateView().delete(request, pk)


def require_public_hotel(hotel_id):
    from booking.hourly_public import PUBLIC_HOTEL_PACKAGES
    hotel = get_object_or_404(Hotel, pk=hotel_id, is_active=True, package__in=PUBLIC_HOTEL_PACKAGES)
    if not hotel.public_booking_enabled:
        raise PermissionDenied('Online booking is unavailable for this hotel.')
    return hotel


class CorePaymentView(APIView):
    permission_classes = [HasBookingAdminKey]

    def post(self, request):
        from booking.serializers import CorePaymentSuccessSerializer
        from booking.views import CorePaymentSuccessView
        serializer = CorePaymentSuccessSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        qs = Booking.objects.filter(source='hourly')
        if data.get('booking_id'):
            qs = qs.filter(pk=data['booking_id'])
        if data.get('booking_public_token'):
            qs = qs.filter(public_token=data['booking_public_token'])
        get_object_or_404(qs)
        return CorePaymentSuccessView().post(request)


class RoomQuantityView(AdminHourlyView):
    def get(self, request):
        from booking.hourly_room_quantity import room_quantity
        hotel = self.hotel(request)
        filters = {}
        for key, model in [('package_id', HourlyPackage), ('room_type_id', RoomType)]:
            if key in request.query_params:
                value = serializers.IntegerField(min_value=1).run_validation(request.query_params[key])
                get_object_or_404(model, pk=value, hotel=hotel)
                filters[key] = value
        data = room_quantity(hotel, **filters)
        return success(data, extra_dict={'count': len(data['room_types'])})


def availability_response(request, *, hotel_id=None, public=True, hotel_envelope=None):
    from booking.hourly_serializers import AvailabilitySearchSerializer
    from booking.hourly_search import search
    raw = request.query_params.dict() if request.method == 'GET' else dict(request.data)
    if hotel_id is not None:
        raw['hotel_id'] = hotel_id
    serializer = AvailabilitySearchSerializer(data=raw)
    serializer.is_valid(raise_exception=True)
    data = serializer.validated_data
    hotels = search(data, public=public)
    if hotel_envelope is not None:
        rows = [room for result in hotels for room in result['room_types']]
        response = hourly_hotel_response(request, hotel_envelope, rows, calculated=True)
    else:
        response = list_response(request, hotels)
    response.data.update({'search': {'kind': data['kind'], 'date': data['date'].isoformat(),
        'start_time': data['start_time'].strftime('%H:%M') if 'start_time' in data else None,
        'duration_hours': data.get('duration_hours'), 'quantity': data['quantity']},
        'core_business_ids': [hotel['core_business_id'] for hotel in hotels],
        'total_room_type_count': sum(len(hotel['room_types']) for hotel in hotels)})
    return response


class PublicAvailabilityView(APIView):
    permission_classes = [AllowAny]

    def get(self, request, hotel_id=None):
        hotel = None
        if hotel_id is not None:
            # Public hotel-scoped URLs identify Core businesses, as OTA does.
            hotel = get_object_or_404(Hotel, core_business_id=hotel_id)
            require_public_hotel(hotel.pk)
            hotel_id = hotel.pk
        return availability_response(request, hotel_id=hotel_id, hotel_envelope=hotel)

    post = get


class AdminAvailabilityView(AdminHourlyView):
    def get(self, request):
        return availability_response(request, hotel_id=self.hotel(request).pk, public=False)

    post = get


class PublicHotelsView(APIView):
    permission_classes = [AllowAny]

    def get(self, request):
        from booking.hourly_serializers import HotelDiscoverySerializer
        from booking.hourly_discovery import discover
        serializer = HotelDiscoverySerializer(data=request.query_params)
        serializer.is_valid(raise_exception=True)
        hotels = discover(serializer.validated_data)
        from booking.hourly_discovery import directory_hotels
        return directory_hotels(request, hotels)


class HourlyHotelIdsView(APIView):
    permission_classes = [HasBookingAdminKey]

    def post(self, request):
        class Input(serializers.Serializer):
            business_ids = serializers.ListField(child=serializers.IntegerField(min_value=1), max_length=5000)
            kinds = serializers.ListField(child=serializers.ChoiceField(choices=['day', 'night', 'hourly']), required=False)
            search = serializers.DictField(required=False)
        serializer = Input(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        if 'search' in data:
            from booking.hourly_serializers import AvailabilitySearchSerializer
            from booking.hourly_search import search
            raw = dict(data['search'])
            # Batch scope comes from the trusted integration input, not nested data.
            raw.pop('core_business_ids', None)
            selection = AvailabilitySearchSerializer(data=raw)
            selection.is_valid(raise_exception=True)
            search_data = selection.validated_data
            kinds = data.get('kinds', [])
            if kinds and search_data['kind'] not in kinds:
                raise ValidationError({'kind': 'Must match the selected stay kinds.'})
            matches = []
            for start in range(0, len(data['business_ids']), 200):
                scope = data['business_ids'][start:start + 200]
                matches.extend(search(dict(search_data, core_business_ids=scope)))
            if search_data['kind'] == 'hourly':
                matches.sort(key=lambda hotel: (hotel['room_types'][0]['selected_offer']['duration_hours'],
                    hotel['room_types'][0]['selected_offer']['unit_price'], hotel['id']))
            return success({'hourly_business_ids': [hotel['core_business_id'] for hotel in matches]})
        if not data['business_ids']:
            return success({'hourly_business_ids': []})
        from booking.hourly_discovery import discover
        hotels = discover({'core_business_ids': data['business_ids']})
        kinds = set(data.get('kinds', []))
        return success({'hourly_business_ids': [h['core_business_id'] for h in hotels
                        if not kinds or kinds.intersection(h['available_kinds'])]})


class PublicHourlyRoomTypesView(APIView):
    permission_classes = [AllowAny]

    def get(self, request):
        business_id = serializers.IntegerField(min_value=1).run_validation(request.query_params.get('business_id'))
        hotel = get_object_or_404(Hotel, core_business_id=business_id)
        hotel = require_public_hotel(hotel.pk)
        from booking.hourly_catalog import room_types
        return hourly_hotel_response(request, hotel, room_types(hotel), calculated=False)


def hourly_hotel_response(request, hotel, rows, *, calculated):
    from booking.serializers import PublicHotelSerializer, MealPlanSerializer
    response = list_response(request, rows)
    response.data['data'] = {
        'hotel': PublicHotelSerializer(hotel).data,
        'meal_plans': MealPlanSerializer(hotel.meal_plans.filter(core_active=True).order_by('name', 'id'), many=True).data,
        'room_types': response.data['data'],
        'availability_calculated': calculated,
        'availability_url': f'/api/v1/public/hourly/hotels/{hotel.core_business_id}/availability/',
    }
    return response


class ReopenHourlyRoomsView(AdminHourlyView):
    def post(self, request):
        from booking.hourly_closures import reopen_selection
        return success(reopen_selection(self.hotel(request), request.data))


class HourlyHotelRateSummariesView(APIView):
    permission_classes = [HasBookingAdminKey]

    def post(self, request):
        ids = serializers.ListField(child=serializers.IntegerField(min_value=1), max_length=5000).run_validation(request.data.get('business_ids'))
        if 'search' in request.data:
            from booking.hourly_serializers import AvailabilitySearchSerializer
            from booking.hourly_search import search
            raw = dict(request.data['search']) if isinstance(request.data['search'], dict) else {}
            raw.pop('core_business_ids', None)
            raw.pop('hotel_id', None)
            serializer = AvailabilitySearchSerializer(data=raw)
            serializer.is_valid(raise_exception=True)
            selection = serializer.validated_data
            rows = []
            for start in range(0, len(ids), 200):
                for hotel in search(dict(selection, core_business_ids=ids[start:start+200])):
                    room = min(hotel['room_types'], key=lambda room: (room['selected_offer']['duration_hours'] if selection['kind'] == 'hourly' else 0, room['selected_offer']['grand_total'], room['id']))
                    offer = room['selected_offer']
                    kind = selection['kind']
                    configured = (next(rate for rate in room['rates']['hourly'] if rate['id'] == room['matched_rate_id'])
                                  if kind == 'hourly' else room['rates'][kind])
                    rates = {kind: None for kind in ('day', 'night', 'hourly')}
                    rates[selection['kind']] = {
                        'kind': selection['kind'], 'currency': offer['currency'],
                        'price': offer['grand_total'], 'unit_price': offer['unit_price'],
                        'quantity': offer['quantity'], 'duration_hours': offer['duration_hours'],
                        'start_at': offer['start_at'], 'end_at': offer['end_at'],
                        'start_time': configured['start_time'], 'end_time': configured['end_time'],
                        'available_24_hours': configured['available_24_hours'],
                        'room_type_id': offer['room_type_id'], 'package_id': offer['package_id'],
                        'availability_calculated': True,
                    }
                    rows.append({'core_business_id': hotel['core_business_id'], 'hourly_stay_rates': rates})
            return success(rows)
        from booking.hourly_discovery import discover
        hotels = discover({'core_business_ids': ids}) if ids else []
        return success([{'core_business_id': hotel['core_business_id'],
                         'hourly_stay_rates': {kind: next((dict(offer, availability_calculated=False, unit_price=offer['price'], quantity=1,
                                 start_at=None, end_at=None, room_type_id=None, package_id=None)
                             for offer in hotel['from_prices'] if offer['kind'] == kind), None)
                             for kind in ('day', 'night', 'hourly')}} for hotel in hotels])
