"""Give every tournament and division a permanent public id.

Three steps because the column is unique and not null: add it nullable, mint
an id for every existing row, then make it unique and required. The generator
is copied rather than imported so this migration keeps meaning what it means if
models.py changes.
"""

import secrets

from django.db import migrations, models

ALPHABET = "0123456789abcdefghjkmnpqrstvwxyz"


def _mint(prefix, taken):
    while True:
        candidate = prefix + "".join(secrets.choice(ALPHABET) for _ in range(8))
        if candidate not in taken:
            taken.add(candidate)
            return candidate


def assign(apps, schema_editor):
    for model_name, prefix in (("Tournament", "t_"), ("Division", "d_")):
        model = apps.get_model("tournaments", model_name)
        taken = set()
        rows = list(model._base_manager.all())
        for row in rows:
            row.public_id = _mint(prefix, taken)
        model._base_manager.bulk_update(rows, ["public_id"])


class Migration(migrations.Migration):
    dependencies = [
        ("tournaments", "0061_official_ratings"),
    ]

    operations = [
        migrations.AddField(
            model_name="tournament",
            name="public_id",
            field=models.CharField(editable=False, max_length=16, null=True),
        ),
        migrations.AddField(
            model_name="division",
            name="public_id",
            field=models.CharField(editable=False, max_length=16, null=True),
        ),
        migrations.RunPython(assign, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="tournament",
            name="public_id",
            field=models.CharField(editable=False, max_length=16, unique=True),
        ),
        migrations.AlterField(
            model_name="division",
            name="public_id",
            field=models.CharField(editable=False, max_length=16, unique=True),
        ),
    ]
