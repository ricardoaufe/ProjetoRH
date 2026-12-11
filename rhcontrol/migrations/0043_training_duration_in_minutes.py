"""Duração dos treinamentos passa de horas para minutos.

- Todo treinamento existente: horas x 60.
- Treinamento cuja data de início cai numa segunda-feira: 30 minutos
  (regra pedida pelo RH para os registros que já estavam no sistema).

Voltar esta migração devolve horas arredondando para cima (30 min -> 1h):
as horas originais das segundas-feiras não são recuperadas. Faça backup do
banco antes de rodar em produção.
"""

import django.core.validators
from django.db import migrations, models
from django.db.models import F

MONDAY_MINUTES = 30
# No lookup week_day do Django, domingo = 1 e segunda-feira = 2,
# em qualquer banco (SQLite, PostgreSQL...).
MONDAY = 2


def hours_to_minutes(apps, schema_editor):
    Training = apps.get_model("rhcontrol", "Training")
    Training.objects.update(training_total_minutes=F("training_total_minutes") * 60)
    Training.objects.filter(start_date__week_day=MONDAY).update(training_total_minutes=MONDAY_MINUTES)


def minutes_to_hours(apps, schema_editor):
    Training = apps.get_model("rhcontrol", "Training")
    trainings = list(Training.objects.only("pk", "training_total_minutes"))
    for training in trainings:
        minutes = training.training_total_minutes or 0
        training.training_total_minutes = -(-minutes // 60)  # arredonda para cima
    Training.objects.bulk_update(trainings, ["training_total_minutes"], batch_size=500)


class Migration(migrations.Migration):

    dependencies = [
        ("rhcontrol", "0042_training_form40b_fields"),
    ]

    operations = [
        migrations.RenameField(
            model_name="training",
            old_name="training_total_hours",
            new_name="training_total_minutes",
        ),
        migrations.AlterField(
            model_name="training",
            name="training_total_minutes",
            field=models.IntegerField(
                help_text="Duração em minutos",
                validators=[django.core.validators.MinValueValidator(1)],
                verbose_name="Duração (minutos)",
            ),
        ),
        migrations.RunPython(hours_to_minutes, minutes_to_hours),
    ]
