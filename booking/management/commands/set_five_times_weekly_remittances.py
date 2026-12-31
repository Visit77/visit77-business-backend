from booking.models import Hotel
from booking.management.commands.set_three_times_weekly_remittances import Command as ScheduledPayoutCommand


class Command(ScheduledPayoutCommand):
    help = "Preview or switch OTA/OTA+PMS hotels to Monday-Friday payouts from next Monday, preserving issued periods."
    target_option = Hotel.RemittancePayoutOption.FIVE_TIMES_WEEKLY
    defer_to_next_week = True
