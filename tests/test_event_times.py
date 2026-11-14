"""Both clock formats schedule the same event, including noon and midnight."""
from datetime import datetime, time, timezone
import unittest

from event_utils import parse_clock_time, parse_local_start, parse_preset_start


class EventClockTests(unittest.TestCase):
    def test_afternoon_formats_are_equivalent_without_locale_configuration(self):
        for value in ('14:00', '14.00', '2:00pm', '2:00 PM', '02:00 PM',
                      '2:00p.m.', '2:00 p. m.', ' 2pm '):
            with self.subTest(value=value):
                self.assertEqual(parse_clock_time(value), time(14))

    def test_midnight_and_noon_use_the_correct_day_hour(self):
        for value in ('0:00', '00:00', '12:00am', '12 AM'):
            self.assertEqual(parse_clock_time(value), time(0))
        for value in ('12:00', '12:00pm', '12 PM'):
            self.assertEqual(parse_clock_time(value), time(12))
        self.assertEqual(parse_clock_time('11:59pm'), time(23, 59))
        self.assertEqual(parse_clock_time('1:02 am'), time(1, 2))
        self.assertEqual(parse_clock_time('1:2'), time(1, 2))

    def test_invalid_and_contradictory_hours_are_not_silently_reinterpreted(self):
        for value in ('', '14', '24:00', '14:00pm', '0:00am', '13pm', '12:60pm',
                      '2:00:00pm', '2:00 evening', '-1:00', '2:00a', '2:00pm extra'):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, '14:00.*2:00pm'):
                parse_clock_time(value)

    def test_full_dates_and_fixed_offsets_preserve_the_same_instant(self):
        expected = int(datetime(2030, 1, 2, 19, tzinfo=timezone.utc).timestamp())
        for date in ('2030-01-02', '02/01/2030', '2030/01/02'):
            for clock in ('14:00', '2:00pm', '2:00 PM'):
                self.assertEqual(parse_local_start(f'{date} {clock}', 'UTC-05:00'),
                                 (expected, 'UTC-05:00'))

    def test_preset_and_custom_dates_accept_both_formats(self):
        now = datetime(2030, 1, 2, 13, tzinfo=timezone.utc)
        for preset in ('today', 'tomorrow', 'two_days', 'week', 'month', 'custom'):
            options = dict(preset=preset, utc_offset='UTC-05:00', now=now, custom_date='03/01/2030')
            with self.subTest(preset=preset):
                self.assertEqual(parse_preset_start(time_value='14:00', **options),
                                 parse_preset_start(time_value='2:00pm', **options))

    def test_past_time_validation_uses_the_converted_am_pm_hour(self):
        options = dict(preset='today', utc_offset='UTC-05:00',
                       now=datetime(2030, 1, 2, 13, tzinfo=timezone.utc))
        for clock in ('02:00', '2am', '12:00 AM'):
            with self.subTest(clock=clock), self.assertRaisesRegex(ValueError, 'ya pasaron'):
                parse_preset_start(time_value=clock, **options)
        self.assertEqual(parse_preset_start(time_value='2pm', **options),
                         parse_preset_start(time_value='14:00', **options))

    def test_midnight_preset_does_not_accidentally_become_noon(self):
        options = dict(preset='tomorrow', utc_offset='UTC+05:30',
                       now=datetime(2030, 1, 2, 13, tzinfo=timezone.utc))
        expected = int(datetime(2030, 1, 2, 18, 30, tzinfo=timezone.utc).timestamp())
        self.assertEqual(parse_preset_start(time_value='12:00am', **options),
                         (expected, 'UTC+05:30'))

    def test_invalid_calendar_dates_still_fail(self):
        for value in ('2030-02-30 2pm', '2030-13-01 14:00', '2030-01-01', ''):
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse_local_start(value, 'UTC')
