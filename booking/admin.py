from django.contrib import admin

from booking.models import AddOn, Booking, DailyInventory, DailyRate, Hotel, MealPlan, Payment, PhysicalRoom, RatePlan, RatePeriod, RoomType, RoomTypeMealPlan


admin.site.register([Hotel, RoomType, MealPlan, RoomTypeMealPlan, PhysicalRoom, RatePlan, RatePeriod, DailyInventory, DailyRate, AddOn, Booking, Payment])


from booking.models import BookingNotificationDelivery


@admin.register(BookingNotificationDelivery)
class BookingNotificationDeliveryAdmin(admin.ModelAdmin):
    list_display = ['booking', 'channel', 'recipient_type', 'status', 'attempts', 'sent_at']
    list_filter = ['status', 'channel', 'recipient_type']
    search_fields = ['booking__booking_code', 'booking__reference', 'recipient']
    readonly_fields = [field.name for field in BookingNotificationDelivery._meta.fields]
    actions = None

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
