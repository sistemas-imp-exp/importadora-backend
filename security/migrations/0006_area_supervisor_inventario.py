from django.db import migrations


def crear_area(apps, schema_editor):
    # Código del que dependen security.permissions.AREA_SUPERVISOR_INVENTARIO y
    # el botón "Corregir" de Entradas: corrige entradas que ya tienen salidas.
    Area = apps.get_model("security", "Area")
    Area.objects.get_or_create(codigo="INVSUP", defaults={"nombre": "Supervisor de Inventario"})


class Migration(migrations.Migration):

    dependencies = [
        ("security", "0005_area_ganado"),
    ]

    operations = [
        migrations.RunPython(crear_area, migrations.RunPython.noop),
    ]
