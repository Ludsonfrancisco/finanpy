# ruff: noqa: E501, I001

from django.db import migrations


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


DROP_TRIGGERS = """
DROP TRIGGER categories_rule_household_insert;
DROP TRIGGER categories_rule_household_update;
"""


class Migration(migrations.Migration):
    dependencies = [('categories', '0008_categoryrule')]

    operations = [migrations.RunSQL(CREATE_TRIGGERS, DROP_TRIGGERS)]
