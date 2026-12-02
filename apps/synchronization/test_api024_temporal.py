from datetime import date, datetime, timedelta, timezone as dt_timezone
from types import SimpleNamespace
from uuid import uuid4

from django.test import SimpleTestCase

from .models import Operacion
from .validation import (capture_interval, declared_clock_skew_exceeds_tolerance,
                         interval_crosses_monthly_cutoff, monthly_cutoff_for)


class MonthlyCutoffTests(SimpleTestCase):
    def test_calendar_month_cutoff_is_local_midnight_in_mexico_city(self):
        january = monthly_cutoff_for(date(2026, 1, 31))
        leap_february = monthly_cutoff_for(date(2028, 2, 29))

        self.assertEqual(january.isoformat(), "2026-02-01T00:00:00-06:00")
        self.assertEqual(leap_february.isoformat(), "2028-03-01T00:00:00-06:00")

    def test_interval_at_last_instant_and_midnight_crosses_once(self):
        cutoff = monthly_cutoff_for(date(2026, 1, 31)).astimezone(dt_timezone.utc)
        just_before = cutoff - timedelta(microseconds=1)

        self.assertFalse(interval_crosses_monthly_cutoff((just_before, just_before)))
        self.assertTrue(interval_crosses_monthly_cutoff((just_before, cutoff)))
        self.assertFalse(interval_crosses_monthly_cutoff((cutoff, cutoff + timedelta(seconds=1))))

    def test_contrastable_capture_and_received_accepted_stamps_are_distinct_fields(self):
        names = {field.name for field in Operacion._meta.fields}
        self.assertTrue({"capture_contrastada_at", "received_at", "accepted_at"}.issubset(names))
        self.assertEqual(monthly_cutoff_for(datetime(2026, 2, 1, tzinfo=dt_timezone.utc)).hour, 0)


class CaptureConfidenceTests(SimpleTestCase):
    def setUp(self):
        self.reference = datetime(2026, 2, 1, 5, 59, 50, tzinfo=dt_timezone.utc)
        self.authorization = SimpleNamespace(server_reference_at=self.reference)

    def test_server_reference_and_monotonic_clock_yield_saved_capture_window(self):
        context = {"declared_at": self.reference + timedelta(seconds=9),
            "server_reference_at": self.reference, "monotonic_elapsed_ms": 10_000,
            "boot_context_id": uuid4(), "time_confidence": "CONTRASTABLE"}

        interval = capture_interval(self.authorization, context)

        self.assertEqual(interval, (self.reference + timedelta(seconds=9), self.reference + timedelta(seconds=11)))
        self.assertFalse(declared_clock_skew_exceeds_tolerance(self.authorization, context))
        self.assertTrue(interval_crosses_monthly_cutoff(interval))

    def test_clock_manipulation_beyond_five_minutes_is_unaccredited(self):
        context = {"declared_at": self.reference + timedelta(minutes=6),
            "server_reference_at": self.reference, "monotonic_elapsed_ms": 0,
            "boot_context_id": uuid4(), "time_confidence": "CONTRASTABLE"}

        self.assertTrue(declared_clock_skew_exceeds_tolerance(self.authorization, context))
