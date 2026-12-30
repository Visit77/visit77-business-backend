from django.db import models


class OTAPhysicalRoomClosure(models.Model):
    physical_room = models.ForeignKey('booking.PhysicalRoom', on_delete=models.PROTECT, related_name='ota_sale_closures')
    start_at = models.DateTimeField()
    end_at = models.DateTimeField(null=True, blank=True)
    note = models.CharField(max_length=500, blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-id']
        constraints = [models.UniqueConstraint(fields=['physical_room'], condition=models.Q(is_active=True),
            name='one_active_ota_room_closure')]
        indexes = [models.Index(fields=['physical_room','is_active','start_at'], name='ota_room_closure_window_idx')]
