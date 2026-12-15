from enum import StrEnum


class NotificationType(StrEnum):
    MAIL = "zimbra_mail"
    SCHEDULE_CHANGE = "schedule_change"
