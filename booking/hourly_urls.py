from django.urls import path
from booking import hourly_views as v
from booking.hourly_list_views import HourlyBookingListView, HourlyNotificationListView, HourlyNotificationStateView

urlpatterns = [
    path('admin/hourly/booking-list/', HourlyBookingListView.as_view()),
    path('admin/hourly/notification-list/', HourlyNotificationListView.as_view()),
    path('admin/hourly/notifications/<int:pk>/read/', HourlyNotificationStateView.as_view()),
    path('admin/hourly/notifications/<int:pk>/noted/', HourlyNotificationStateView.as_view()),

    path('admin/hourly/rate-summaries/', v.HourlyHotelRateSummariesView.as_view()),
    path('admin/hourly/hotel-ids/', v.HourlyHotelIdsView.as_view()),
    path('admin/hourly/packages/', v.PackagesView.as_view()),
    path('admin/hourly/packages/<int:pk>/', v.PackagesView.as_view()),
    path('admin/hourly/packages/<int:pk>/room-types/', v.PackageRoomTypesView.as_view()),
    path('admin/hourly/room-types/', v.RoomTypesView.as_view()),
    path('admin/hourly/room-quantity/', v.RoomQuantityView.as_view()),
    path('admin/hourly/room-selection/', v.RoomsView.as_view(), name='hourly-room-selection'),
    path('admin/hourly/rooms/', v.RoomsView.as_view()),
    path('admin/hourly/rooms/<int:pk>/', v.RoomsView.as_view()),
    path('admin/hourly/rooms/<int:pk>/ready/', v.RoomReadyView.as_view()),
    path('admin/hourly/closures/reopen/', v.ReopenHourlyRoomsView.as_view()),
    path('admin/hourly/closures/', v.ClosuresView.as_view()),
    path('admin/hourly/closures/<int:pk>/', v.ClosuresView.as_view()),
    path('admin/hourly/availability/', v.AdminAvailabilityView.as_view()),
    path('admin/hourly/estimate/', v.AdminEstimateView.as_view()),
    path('admin/hourly/bookings/', v.BookingsView.as_view()),
    path('admin/hourly/bookings/<uuid:pk>/', v.BookingsView.as_view()),
    path('admin/hourly/guests/', v.BookingsView.as_view()),
    path('admin/hourly/room-board/', v.BookingsView.as_view()),
    path('admin/hourly/payments/core-success/', v.CorePaymentView.as_view()),
    path('admin/hourly/notifications/', v.NotificationsView.as_view()),
    path('admin/hourly/notifications/<int:pk>/', v.NotificationsView.as_view()),
    path('admin/hourly/notification-list/<int:pk>/', HourlyNotificationStateView.as_view()),
    path('admin/hourly/revenue/', v.RevenueView.as_view()),
    path('public/hourly/room-types/', v.PublicHourlyRoomTypesView.as_view()),
    path('public/hourly/hotels/', v.PublicHotelsView.as_view()),
    path('public/hourly/hotels/<int:hotel_id>/packages/', v.PublicPackagesView.as_view()),
    path('public/hourly/hotels/<int:hotel_id>/availability/', v.PublicAvailabilityView.as_view()),
    path('public/hourly/availability/', v.PublicAvailabilityView.as_view()),
    path('public/hourly/estimate/', v.PublicEstimateView.as_view()),
    path('public/hourly/bookings/', v.PublicBookingsView.as_view()),
    path('public/hourly/bookings/<uuid:public_token>/', v.PublicBookingsView.as_view()),
    path('public/hourly/bookings/<uuid:public_token>/aya-payment/', v.PublicPaymentView.as_view()),
    path('public/hourly/bookings/<uuid:public_token>/cancel/', v.PublicCancelView.as_view()),
]
for endpoint, kind in [('day-rate', 'day'), ('night-rate', 'night'), ('hourly-rates', 'hourly')]:
    urlpatterns += [path(f'admin/hourly/packages/<int:pk>/{endpoint}/', v.RatesView.as_view(), {'kind': kind})]
urlpatterns += [path('admin/hourly/packages/<int:pk>/hourly-rates/<int:rate_id>/', v.RatesView.as_view(), {'kind': 'hourly'})]
for op in ['check-in', 'check-out', 'cancel', 'payments']:
    urlpatterns += [path(f'admin/hourly/bookings/<uuid:pk>/{op}/', v.BookingActionView.as_view(), {'operation': op})]
