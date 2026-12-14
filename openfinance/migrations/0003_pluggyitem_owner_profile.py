# ruff: noqa: E501, I001

from django.db import migrations, models


# SQLite adds a column by rebuilding the table, and the link triggers name
# openfinance_pluggyitem in their WHEN clause. They have to step aside for the
# rebuild and come back exactly as 0002 wrote them.
DROP_TRIGGERS = """
DROP TRIGGER openfinance_link_household_insert;
DROP TRIGGER openfinance_link_household_update;
"""


CREATE_TRIGGERS = """
CREATE TRIGGER openfinance_link_household_insert
BEFORE INSERT ON openfinance_pluggyaccountlink
WHEN (SELECT household_id FROM accounts_account WHERE id = NEW.account_id)
         != NEW.household_id
     OR (SELECT household_id FROM openfinance_pluggyitem WHERE id = NEW.item_id)
         != NEW.household_id
BEGIN
    SELECT RAISE(ABORT, 'pluggy account link crosses household boundary');
END;

CREATE TRIGGER openfinance_link_household_update
BEFORE UPDATE ON openfinance_pluggyaccountlink
WHEN (SELECT household_id FROM accounts_account WHERE id = NEW.account_id)
         != NEW.household_id
     OR (SELECT household_id FROM openfinance_pluggyitem WHERE id = NEW.item_id)
         != NEW.household_id
BEGIN
    SELECT RAISE(ABORT, 'pluggy account link crosses household boundary');
END;
"""


class Migration(migrations.Migration):

    dependencies = [
        ('openfinance', '0002_enforce_pluggy_boundaries'),
    ]

    operations = [
        migrations.RunSQL(DROP_TRIGGERS, CREATE_TRIGGERS),
        migrations.AddField(
            model_name='pluggyitem',
            name='owner_profile',
            field=models.CharField(
                choices=[('self', 'Eu'), ('spouse', 'Esposa')],
                default='self',
                max_length=12,
            ),
        ),
        migrations.RunSQL(CREATE_TRIGGERS, DROP_TRIGGERS),
    ]
