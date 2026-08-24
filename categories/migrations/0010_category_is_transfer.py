# ruff: noqa: E501, I001

from django.db import migrations, models


# SQLite adds a column by rebuilding the table, and the rule triggers name
# categories_category in their WHEN clause. They have to step aside for the
# rebuild and come back exactly as 0009 wrote them.
DROP_TRIGGERS = """
DROP TRIGGER categories_rule_household_insert;
DROP TRIGGER categories_rule_household_update;
"""


CREATE_TRIGGERS = """
CREATE TRIGGER categories_rule_household_insert
BEFORE INSERT ON categories_categoryrule
WHEN (SELECT household_id FROM categories_category WHERE id = NEW.category_id)
     != NEW.household_id
BEGIN
    SELECT RAISE(ABORT, 'category rule crosses household boundary');
END;

CREATE TRIGGER categories_rule_household_update
BEFORE UPDATE ON categories_categoryrule
WHEN (SELECT household_id FROM categories_category WHERE id = NEW.category_id)
     != NEW.household_id
BEGIN
    SELECT RAISE(ABORT, 'category rule crosses household boundary');
END;
"""


class Migration(migrations.Migration):
    dependencies = [('categories', '0009_enforce_category_rule_boundary')]

    operations = [
        migrations.RunSQL(DROP_TRIGGERS, CREATE_TRIGGERS),
        migrations.AddField(
            model_name='category',
            name='is_transfer',
            field=models.BooleanField(
                default=False,
                help_text=(
                    'Movimenta dinheiro entre contas do próprio Lar. Continua no '
                    'saldo e fica fora dos totais de gasto.'
                ),
                verbose_name='transferência entre contas',
            ),
        ),
        migrations.RunSQL(CREATE_TRIGGERS, DROP_TRIGGERS),
    ]
