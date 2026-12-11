"""Duração dos treinamentos em minutos (migração 0043 e exibição)."""
from datetime import date

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase

from rhcontrol.forms import TrainingForm
from rhcontrol.models import Training
from rhcontrol.models.training import format_minutes

BEFORE = [('rhcontrol', '0042_training_form40b_fields')]
AFTER = [('rhcontrol', '0043_training_duration_in_minutes')]

MONDAY = date(2026, 11, 9)
TUESDAY = date(2026, 11, 10)


class FormatMinutesTests(TestCase):

    def test_formats_minutes_hours_and_both(self):
        cases = {30: '30 min', 45: '45 min', 60: '1h', 90: '1h30', 480: '8h', 125: '2h05', 0: '0 min'}
        for minutes, expected in cases.items():
            with self.subTest(minutes=minutes):
                self.assertEqual(format_minutes(minutes), expected)

    def test_empty_duration_shows_nothing(self):
        self.assertEqual(format_minutes(None), '')

    def test_training_shows_its_duration(self):
        self.assertEqual(Training(training_name='NR-12', training_total_minutes=90).duration_display, '1h30')


class TrainingFormMinutesTests(TestCase):

    def test_zero_minutes_is_rejected(self):
        form = TrainingForm(data={'training_name': 'NR-12', 'training_location_type': 'Interno', 'training_total_minutes': 0})
        self.assertIn('training_total_minutes', form.errors)


class DurationMigrationTests(TransactionTestCase):
    """Roda a migração de verdade, sobre dados gravados ainda em horas."""

    def _migrate(self, target):
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate(target)
        return executor.loader.project_state(target).apps

    def tearDown(self):
        self._migrate(executor_leaf())

    def test_hours_become_minutes_and_mondays_become_30(self):
        old_apps = self._migrate(BEFORE)
        OldTraining = old_apps.get_model('rhcontrol', 'Training')
        monday = OldTraining.objects.create(training_name='Segunda', training_total_hours=2, start_date=MONDAY)
        tuesday = OldTraining.objects.create(training_name='Terça', training_total_hours=8, start_date=TUESDAY)
        no_date = OldTraining.objects.create(training_name='Sem data', training_total_hours=1)

        new_apps = self._migrate(AFTER)
        NewTraining = new_apps.get_model('rhcontrol', 'Training')
        minutes = dict(NewTraining.objects.values_list('pk', 'training_total_minutes'))

        self.assertEqual(minutes, {monday.pk: 30, tuesday.pk: 480, no_date.pk: 60})

    def test_reverting_brings_hours_back_rounded_up(self):
        new_apps = self._migrate(AFTER)
        NewTraining = new_apps.get_model('rhcontrol', 'Training')
        short = NewTraining.objects.create(training_name='Curto', training_total_minutes=30)
        long = NewTraining.objects.create(training_name='Longo', training_total_minutes=480)

        old_apps = self._migrate(BEFORE)
        OldTraining = old_apps.get_model('rhcontrol', 'Training')
        hours = dict(OldTraining.objects.values_list('pk', 'training_total_hours'))

        self.assertEqual(hours, {short.pk: 1, long.pk: 8})


def executor_leaf():
    executor = MigrationExecutor(connection)
    return executor.loader.graph.leaf_nodes('rhcontrol')
