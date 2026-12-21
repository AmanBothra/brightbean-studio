"""Cover individual, bulk and cascading deletions of recurring schedules."""

from django.db.models.signals import pre_delete
from django.dispatch import receiver

from . import recurrence
from .models import RecurrenceRule


@receiver(pre_delete, sender=RecurrenceRule, dispatch_uid="calendar.withdraw_deleted_series")
def withdraw_deleted_series(sender, instance, **kwargs):
    recurrence.stop_deleted_series(instance)
