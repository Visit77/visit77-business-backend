from django.shortcuts import get_object_or_404
from rest_framework import serializers
from rest_framework.views import APIView
from booking.permissions import HasBookingAdminKey
from booking.models import RoomType, PhysicalRoom, OTAPhysicalRoomClosure
from booking.ota_room_closures import require_physical_inventory,closure_statuses,condition_data,close_selection,reopen_selection
from config.response_formatter import success


class OTAInventoryView(APIView):
    permission_classes=[HasBookingAdminKey]
    business_scoped=True

    def hotel(self,request):
        from booking.views import OTARoomSelectionView
        hotel=OTARoomSelectionView._hotel(request)
        require_physical_inventory(hotel)
        return hotel

    def room_type(self,request,hotel):
        if 'room_type_id' not in request.query_params:return None
        pk=serializers.IntegerField(min_value=1).run_validation(request.query_params['room_type_id'])
        return get_object_or_404(RoomType,pk=pk,hotel=hotel)


class OTARoomQuantityView(OTAInventoryView):
    def get(self,request):
        hotel=self.hotel(request);rt=self.room_type(request,hotel)
        from booking.ota_room_quantity import room_quantity
        data=room_quantity(hotel,room_type_id=rt.pk if rt else None)
        return success(data,extra_dict={'count':len(data['room_types'])})


class OTASelectedRoomsView(OTAInventoryView):
    def get(self,request,pk=None):
        hotel=self.hotel(request);rt=self.room_type(request,hotel)
        rooms=PhysicalRoom.objects.filter(hotel=hotel,is_active=True,ota_enabled=True).select_related('room_type')
        if rt:rooms=rooms.filter(room_type=rt)
        if pk is not None:rooms=rooms.filter(pk=pk)
        rooms=list(rooms.order_by('building','floor','room_number','id'))
        statuses=closure_statuses(rooms,hotel)
        close=serializers.BooleanField().run_validation(request.query_params.get('close',False))
        reopen=serializers.BooleanField().run_validation(request.query_params.get('reopen',False))
        if close and reopen:raise serializers.ValidationError('Use close=true or reopen=true, not both.')
        rows=[{'id':room.pk,'room_number':room.room_number,'room_type_id':room.room_type_id,'room_type_name':room.room_type.name,
            'floor':room.floor,'building':room.building,'status':room.status,'ota_enabled':True,'is_selected':True,
            **statuses[room.pk]} for room in rooms]
        if close:rows=[r for r in rows if not r['has_close_condition']]
        if reopen:rows=[r for r in rows if r['has_close_condition']]
        if pk is not None:
            if not rows:
                from rest_framework.exceptions import NotFound
                raise NotFound('Selected OTA room not found.')
            return success(rows[0])
        return success(rows)


class OTARoomClosuresView(OTAInventoryView):
    def get(self,request):
        hotel=self.hotel(request);rt=self.room_type(request,hotel)
        qs=OTAPhysicalRoomClosure.objects.filter(physical_room__hotel=hotel,is_active=True,
            physical_room__is_active=True,physical_room__ota_enabled=True)
        from django.db.models import Q
        from django.utils import timezone
        qs=qs.filter(Q(end_at__isnull=True)|Q(end_at__gt=timezone.now()))
        if rt:qs=qs.filter(physical_room__room_type=rt)
        return success([condition_data(c,hotel) for c in qs])

    def post(self,request):
        return success(close_selection(self.hotel(request),request.data),status=201,status_code=201)


class OTAReopenRoomsView(OTAInventoryView):
    def post(self,request):
        return success(reopen_selection(self.hotel(request),request.data))
