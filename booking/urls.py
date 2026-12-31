from booking.notification_views import BookingNotificationDeliveryView
from booking.core_room_rates import CoreRoomTypeRatePlansView
from booking.coupon_views import CouponCampaignAdminView, CouponCampaignDetailView, CouponCampaignDiscoveryView, CouponClaimView, MyCouponDetailView, MyCouponsView
from booking.directory_pricing import AdminDirectoryMinimumPricesView
from django.urls import path
from rest_framework.routers import DefaultRouter

from booking.views import (
    AddOnTemplateView,
    AdminReservationView,
    AddOnTemplateRequestViewSet,
    AddOnViewSet,
    BookingViewSet,
    CorePaymentSuccessView,
    PublicZeroBalanceConfirmView,
    CoreSyncView,
    CoreEventView,
    DailyInventoryViewSet,
    DailyRateViewSet,
    HotelViewSet,
    HotelGuestListView,
    HotelGuestStayHistoryView,
    IntegrationStatusView,
    MealPlanViewSet,
    MyBookingHistoryDeleteView,
    MyBookingHistoryView,
    OTARevenueView,
    OTAInvoiceChargeViewSet,
    OTAInventoryClosureViewSet,
    PMSAvailableRoomSearchView,
    PMSInvoiceChargeViewSet,
    OTARoomHistoryView,
    OTARecordListView,
    OTAGuestRecordListView,
    OTARoomSelectionView,
    OTAHotelNotificationReadView,
    OTAHotelNotificationDetailView,
    OTAHotelNotificationView,
    OTARoomSaleStatusView,
    PhysicalRoomViewSet,
    PhysicalRoomBlockViewSet,
    PublicAvailabilityView,
    PublicAYAPaymentView,
    PublicBookingCreateView,
    PublicBookingEstimateView,
    PublicBookingDetailView,
    PublicReceiptPDFView,
    AdminReceiptDetailView,
    PublicInvoicePDFView,
    PublicDemoPaymentView,
    PublicGlobalAvailabilityView,
    AdminAvailableHotelIdsView,
    AdminOTAHotelIdsView,
    PublicStayBillView,
    PublicHotelAddOnsView,
    PublicHotelMealPlanView,
    PublicHotelRoomTypeCatalogView,
    PublicOTARoomTypeCatalogView,
    RatePlanViewSet,
    RatePeriodViewSet,
    RoomBoardView,
    RoomTypeMealPlanViewSet,
    RoomTypeViewSet,
    SuperAdminAddOnTemplateRequestViewSet,
    SuperAdminAddOnTemplateViewSet,
    SuperAdminOTABookingDashboardView,
    SuperAdminOTABookingDetailView,
    SuperAdminOTABookingFollowUpView,
    SuperAdminOTABookingListView,
    SuperAdminOTABookingNoShowView,
    WalkInBookingView,
    WalkInBookingV2View,
)
from booking.remittance_views import (
    HotelAvailableRevenueView,
    HotelHeldFundsView,
    HotelRefundsView,
    HotelRemittanceActorDeleteView,
    HotelRemittanceActorListCreateView,
    HotelRemittanceDetailView,
    HotelRemittanceListView,
    HotelRemittancePDFView,
    HotelRemittanceReceiveView,
    SuperAdminCommissionRateView,
    SuperAdminHotelPayoutOptionView,
    SuperAdminRemittanceActorDeleteView,
    SuperAdminRemittanceActorListCreateView,
    SuperAdminRemittanceAdjustmentView,
    SuperAdminRemittanceCheckView,
    SuperAdminRemittanceDetailView,
    SuperAdminRemittanceHistoryView,
    SuperAdminHotelUnpaidRemittanceListView,
    SuperAdminRemittanceListView,
    SuperAdminRemittancePaymentListView,
    SuperAdminRemittancePaymentDateView,
    SuperAdminRemittancePDFView,
    SuperAdminRemittancePayView,
    SuperAdminRemittanceReopenReceiptView,
    SuperAdminRemittanceReceiptView,
    SuperAdminRemittanceResetToPendingView,
)


router = DefaultRouter()
router.register("admin/hotels", HotelViewSet, basename="hotel")
router.register("admin/ota-invoice-charges", OTAInvoiceChargeViewSet, basename="ota-invoice-charge")
router.register("admin/ota-inventory-closures", OTAInventoryClosureViewSet, basename="ota-inventory-closure")
router.register("admin/pms-invoice-charges", PMSInvoiceChargeViewSet, basename="pms-invoice-charge")
router.register("admin/room-types", RoomTypeViewSet, basename="room-type")
router.register("admin/meal-plans", MealPlanViewSet, basename="meal-plan")
router.register("admin/room-type-meal-plans", RoomTypeMealPlanViewSet, basename="room-type-meal-plan")
router.register("admin/physical-rooms", PhysicalRoomViewSet, basename="physical-room")
router.register("admin/room-blocks", PhysicalRoomBlockViewSet, basename="room-block")
router.register("admin/rate-plans", RatePlanViewSet, basename="rate-plan")
router.register("admin/inventory", DailyInventoryViewSet, basename="inventory")
router.register("admin/rates", DailyRateViewSet, basename="daily-rate")
router.register("admin/rate-periods", RatePeriodViewSet, basename="rate-period")
router.register("admin/add-ons", AddOnViewSet, basename="add-on")
router.register("admin/add-on-template-requests", AddOnTemplateRequestViewSet, basename="add-on-template-request")
router.register("admin/bookings", BookingViewSet, basename="booking")
router.register("superadmin/add-on-templates", SuperAdminAddOnTemplateViewSet, basename="superadmin-add-on-template")
router.register("superadmin/add-on-template-requests", SuperAdminAddOnTemplateRequestViewSet, basename="superadmin-add-on-template-request")

from booking.pms_charge_views import (PMSStayChargesView, PMSChargeIssueInvoiceView, PMSSettleAllView,
    PMSSelectedIssueInvoicesView, PMSSettleSelectedView, PMSInvoiceReversePaymentsView)

from booking.pms_hourly_rooms import PMSHourlyRoomsView

from booking.ota_room_inventory_views import OTARoomQuantityView, OTASelectedRoomsView, OTARoomClosuresView, OTAReopenRoomsView

urlpatterns = [
    path("admin/bookings/<uuid:booking_id>/invoices/<uuid:invoice_id>/reverse-payments/", PMSInvoiceReversePaymentsView.as_view()),
    path("admin/bookings/<uuid:booking_id>/charges/issue-invoices/", PMSSelectedIssueInvoicesView.as_view()),
    path("admin/bookings/<uuid:booking_id>/settle-selected/", PMSSettleSelectedView.as_view()),
    path("admin/ota-rooms/room-quantity/", OTARoomQuantityView.as_view()),
    path("admin/ota-rooms/rooms/", OTASelectedRoomsView.as_view()),
    path("admin/ota-rooms/rooms/<int:pk>/", OTASelectedRoomsView.as_view()),
    path("admin/ota-rooms/closures/", OTARoomClosuresView.as_view()),
    path("admin/ota-rooms/reopen/", OTAReopenRoomsView.as_view()),
    path("admin/ota-rooms/closures/reopen/", OTAReopenRoomsView.as_view()),
    path("admin/room-board/hourly-rooms/", PMSHourlyRoomsView.as_view(), name="pms-hourly-rooms"),
    path("admin/bookings/<uuid:booking_id>/charges/", PMSStayChargesView.as_view()),
    path("admin/bookings/<uuid:booking_id>/charges/<uuid:charge_id>/", PMSStayChargesView.as_view()),
    path("admin/bookings/<uuid:booking_id>/charges/<uuid:charge_id>/issue-invoice/", PMSChargeIssueInvoiceView.as_view()),
    path("admin/bookings/<uuid:booking_id>/settle-all/", PMSSettleAllView.as_view()),
    path("admin/bookings/<uuid:booking_id>/notification-deliveries/", BookingNotificationDeliveryView.as_view()),
    path("superadmin/remittance-actors/", SuperAdminRemittanceActorListCreateView.as_view()),
    path("superadmin/remittance-actors/<uuid:actor_id>/", SuperAdminRemittanceActorDeleteView.as_view()),
    path("superadmin/remittance-commission-rates/", SuperAdminCommissionRateView.as_view()),
    path(
        "superadmin/hotels/<int:hotel_id>/remittance-payout-option/",
        SuperAdminHotelPayoutOptionView.as_view(),
    ),
    path("superadmin/remittances/", SuperAdminRemittanceListView.as_view()),
    path("superadmin/hotels/<int:hotel_id>/remittances/unpaid/", SuperAdminHotelUnpaidRemittanceListView.as_view()),
    path("superadmin/remittances/history/", SuperAdminRemittanceHistoryView.as_view()),
    path(
        "superadmin/remittances/payment-list/",
        SuperAdminRemittancePaymentListView.as_view(),
    ),
    path(
        "superadmin/remittances/payment-list/<str:payout_date>/",
        SuperAdminRemittancePaymentDateView.as_view(),
    ),
    path(
        "superadmin/remittances/payment-list/<str:payout_date>/export/",
        SuperAdminRemittancePaymentDateView.as_view(export=True),
    ),
    path("superadmin/remittances/<int:remittance_id>/", SuperAdminRemittanceDetailView.as_view()),
    path("superadmin/remittances/<int:remittance_id>/export/", SuperAdminRemittanceDetailView.as_view(export=True)),
    path("superadmin/remittances/<int:remittance_id>/pdf/", SuperAdminRemittancePDFView.as_view()),
    path("superadmin/remittances/<int:remittance_id>/check/", SuperAdminRemittanceCheckView.as_view()),
    path(
        "superadmin/remittances/<int:remittance_id>/adjustment/",
        SuperAdminRemittanceAdjustmentView.as_view(),
    ),
    path(
        "superadmin/remittances/<int:remittance_id>/receipt/",
        SuperAdminRemittanceReceiptView.as_view(),
    ),
    path("superadmin/remittances/<int:remittance_id>/pay/", SuperAdminRemittancePayView.as_view()),
    path(
        "superadmin/remittances/<int:remittance_id>/reopen-receipt/",
        SuperAdminRemittanceReopenReceiptView.as_view(),
    ),
    path(
        "superadmin/remittances/<int:remittance_id>/reset-to-pending/",
        SuperAdminRemittanceResetToPendingView.as_view(),
    ),
    path("superadmin/ota-bookings/", SuperAdminOTABookingListView.as_view()),
    path(
        "superadmin/ota-bookings/<uuid:booking_id>/",
        SuperAdminOTABookingDetailView.as_view(),
    ),
    path(
        "superadmin/ota-bookings/<uuid:booking_id>/follow-up/",
        SuperAdminOTABookingFollowUpView.as_view(),
    ),
    path(
        "superadmin/ota-bookings/<uuid:booking_id>/no-show/",
        SuperAdminOTABookingNoShowView.as_view(),
    ),
    path("superadmin/ota-booking-dashboard/", SuperAdminOTABookingDashboardView.as_view()),
    path("admin/integration-status/", IntegrationStatusView.as_view()),
    path("admin/add-on-templates/", AddOnTemplateView.as_view()),
    path("admin/room-board/", RoomBoardView.as_view()),
    path("admin/guests/", HotelGuestListView.as_view()),
    path("admin/guests/<int:profile_id>/stay-history/", HotelGuestStayHistoryView.as_view()),
    path("admin/available-rooms/search/", PMSAvailableRoomSearchView.as_view()),
    path("admin/ota-rooms/selection/", OTARoomSelectionView.as_view()),
    path("admin/ota-rooms/room-selection/", OTARoomSelectionView.as_view()),
    path("admin/ota-notifications/", OTAHotelNotificationView.as_view()),
    path(
        "admin/ota-notifications/<int:notification_id>/read/",
        OTAHotelNotificationReadView.as_view(),
    ),
    path(
        "admin/ota-notifications/<int:notification_id>/",
        OTAHotelNotificationDetailView.as_view(),
    ),
    path("admin/ota-records/", OTARecordListView.as_view()),
    path("admin/ota-guest-records/", OTAGuestRecordListView.as_view()),
    path("admin/ota-revenue/", OTARevenueView.as_view()),
    path("admin/ota-revenue/available/", HotelAvailableRevenueView.as_view()),
    path("admin/ota-revenue/held-funds/", HotelHeldFundsView.as_view()),
    path("admin/ota-revenue/refunds/", HotelRefundsView.as_view()),
    path("admin/remittance-checkers/", HotelRemittanceActorListCreateView.as_view()),
    path("admin/remittance-checkers/<uuid:actor_id>/", HotelRemittanceActorDeleteView.as_view()),
    path("admin/remittances/", HotelRemittanceListView.as_view()),
    path("admin/remittances/<int:remittance_id>/", HotelRemittanceDetailView.as_view()),
    path("admin/remittances/<int:remittance_id>/export/", HotelRemittanceDetailView.as_view(export=True)),
    path("admin/remittances/<int:remittance_id>/pdf/", HotelRemittancePDFView.as_view()),
    path("admin/remittances/<int:remittance_id>/receive/", HotelRemittanceReceiveView.as_view()),
    path("admin/ota-rooms/<int:physical_room_id>/history/", OTARoomHistoryView.as_view()),
    path("admin/ota-rooms/<int:physical_room_id>/sale-status/", OTARoomSaleStatusView.as_view()),
    path("admin/walk-in-bookings/", WalkInBookingView.as_view()),
    path("admin/walk-in-booking-v2/", WalkInBookingV2View.as_view()),
    path("admin/reservations/", AdminReservationView.as_view()),
    path(
        "admin/receipts/<uuid:receipt_id>/",
        AdminReceiptDetailView.as_view(),
    ),
    path("public/search/availability/", PublicGlobalAvailabilityView.as_view()),
    path("admin/coupon-campaigns/", CouponCampaignAdminView.as_view()),
    path("admin/coupon-campaigns/<int:campaign_id>/", CouponCampaignAdminView.as_view()),
    path("coupon-campaigns/", CouponCampaignDiscoveryView.as_view()),
    path("coupon-campaigns/<int:campaign_id>/", CouponCampaignDetailView.as_view()),
    path("coupon-campaigns/<int:campaign_id>/claim/", CouponClaimView.as_view()),
    path("me/coupons/", MyCouponsView.as_view()),
    path("me/coupons/<uuid:coupon_id>/", MyCouponDetailView.as_view()),
    path("admin/core-room-types/<int:core_room_type_id>/rate-plans/", CoreRoomTypeRatePlansView.as_view()),
    path("admin/directory/minimum-room-prices/", AdminDirectoryMinimumPricesView.as_view()),
    path("admin/availability/hotel-ids/", AdminAvailableHotelIdsView.as_view()),
    path("admin/ota/hotel-ids/", AdminOTAHotelIdsView.as_view()),
    path("public/hotels/<int:core_business_id>/ota-room-types/", PublicOTARoomTypeCatalogView.as_view()),
    path("public/hotels/<int:core_business_id>/room-types/", PublicHotelRoomTypeCatalogView.as_view()),
    path("public/room-types/", PublicHotelRoomTypeCatalogView.as_view()),
    path("public/hotels/<int:core_business_id>/availability/", PublicAvailabilityView.as_view()),
    path("public/hotels/<int:core_business_id>/add-ons/", PublicHotelAddOnsView.as_view()),
    path("public/hotels/<int:core_business_id>/meal-plans/", PublicHotelMealPlanView.as_view()),
    path("public/bookings/estimate/", PublicBookingEstimateView.as_view()),
    path("public/my-bookings/", MyBookingHistoryView.as_view()),
    path("public/my-bookings/<uuid:booking_id>/", MyBookingHistoryDeleteView.as_view()),
    path("public/bookings/", PublicBookingCreateView.as_view()),
    path("public/bookings/<uuid:public_token>/", PublicBookingDetailView.as_view()),
    path(
        "public/bookings/<uuid:public_token>/receipts/<uuid:payment_id>/pdf/",
        PublicReceiptPDFView.as_view(),
    ),
    path(
        "public/bookings/<uuid:public_token>/invoices/<uuid:invoice_id>/pdf/",
        PublicInvoicePDFView.as_view(),
    ),
    path("public/bookings/<uuid:public_token>/stay-bill/", PublicStayBillView.as_view()),
    path("public/bookings/<uuid:public_token>/aya-payment/", PublicAYAPaymentView.as_view()),
    path("public/bookings/<uuid:public_token>/confirm-zero-balance/", PublicZeroBalanceConfirmView.as_view()),
    path("public/bookings/<uuid:public_token>/demo-payment/", PublicDemoPaymentView.as_view()),
    path("admin/core-sync/businesses/<int:core_business_id>/", CoreSyncView.as_view()),
    path("admin/core-events/", CoreEventView.as_view()),
    path("admin/payments/core-success/", CorePaymentSuccessView.as_view()),
] + router.urls

from booking.hourly_urls import urlpatterns as hourly_urlpatterns
urlpatterns += hourly_urlpatterns
