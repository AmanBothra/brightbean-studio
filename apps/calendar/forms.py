from django import forms

from .models import RecurrenceRule


class RecurrenceForm(forms.Form):
    """Used by both the schedule popover and the series editor."""

    recurrence_frequency = forms.ChoiceField(choices=RecurrenceRule.Frequency.choices)
    recurrence_interval = forms.IntegerField(min_value=1, max_value=365)
    recurrence_end_date = forms.DateField(required=False, input_formats=["%Y-%m-%d"])
    recurrence_request_id = forms.UUIDField(required=False)

    def __init__(self, *args, start_date, **kwargs):
        super().__init__(*args, **kwargs)
        self.start_date = start_date

    def clean_recurrence_end_date(self):
        end = self.cleaned_data["recurrence_end_date"]
        if end and end <= self.start_date:
            raise forms.ValidationError("Choose an end date after the first post.")
        return end
