# ruff: noqa: E501, I001

from django.db import migrations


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


DROP_TRIGGERS = """
DROP TRIGGER openfinance_link_household_insert;
DROP TRIGGER openfinance_link_household_update;
"""


class Migration(migrations.Migration):
    dependencies = [('openfinance', '0001_initial')]

    operations = [migrations.RunSQL(CREATE_TRIGGERS, DROP_TRIGGERS)]
