from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('cartera', '0007_pago_descuento_nomina'),
    ]

    operations = [
        migrations.AlterField(
            model_name='pagocliente',
            name='tipo',
            field=models.CharField(choices=[('T', 'Transferencia'), ('E', 'Efectivo'), ('A', 'Efectivo a Tesorería'), ('AA', 'Efectivo Arriaga / Mapastepec'), ('N', 'Descuento de nómina'), ('O', 'Depósito a otra cuenta')], max_length=2),
        ),
    ]
