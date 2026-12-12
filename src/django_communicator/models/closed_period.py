# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

from django.core.exceptions import ValidationError
from django.db import models
from django_utils.models.base_model import BaseModel


class ClosedPeriod(BaseModel):
    """Days a send policy is closed (a holiday break), in the channel calendar; both ends inclusive."""

    policy = models.ForeignKey(
        "django_communicator.SendPolicy", on_delete=models.CASCADE, related_name="closed_periods"
    )
    start_date = models.DateField()
    end_date = models.DateField()
    label = models.CharField(max_length=128)

    class Meta:
        ordering = ["policy", "start_date", "end_date"]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(end_date__gte=models.F("start_date")), name="closedperiod_end_not_before_start"
            )
        ]

    def __str__(self) -> str:
        return f"{self.label} {self.start_date}–{self.end_date}"

    def clean(self) -> None:
        super().clean()
        if self.end_date < self.start_date:
            raise ValidationError({"end_date": "end_date must not be before start_date"})
