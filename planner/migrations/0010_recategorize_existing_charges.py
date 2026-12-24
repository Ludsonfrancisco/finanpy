from django.db import migrations


def recategorize_forward(apps, schema_editor):
    from planner.categorization import (
        PLUGGY_CATEGORY_MAP,
        match_merchant_rule,
        resolve_charge_category,
    )

    CardStatementCharge = apps.get_model('planner', 'CardStatementCharge')
    qs = CardStatementCharge.objects.exclude(category_source='manual').order_by('id')
    batch = []

    for ch in qs.iterator(chunk_size=500):
        dirty = False
        raw_cat = (ch.raw_category or ch.category or '').strip()
        if not ch.raw_category and ch.category:
            ch.raw_category = ch.category
            dirty = True

        should_resolve = (
            raw_cat == ''
            or raw_cat.lower() in PLUGGY_CATEGORY_MAP
            or match_merchant_rule(ch.description) is not None
        )
        if should_resolve:
            new_cat, new_src = resolve_charge_category(
                ch.description,
                raw_category=raw_cat,
                household_rules=None,
            )
            if ch.category != new_cat or ch.category_source != new_src:
                ch.category = new_cat
                ch.category_source = new_src
                dirty = True

        if dirty:
            batch.append(ch)

        if len(batch) >= 500:
            CardStatementCharge.objects.bulk_update(
                batch,
                ['category', 'category_source', 'raw_category'],
            )
            batch.clear()

    if batch:
        CardStatementCharge.objects.bulk_update(
            batch,
            ['category', 'category_source', 'raw_category'],
        )


def recategorize_backward(apps, schema_editor):
    CardStatementCharge = apps.get_model('planner', 'CardStatementCharge')
    batch = []
    for ch in CardStatementCharge.objects.exclude(raw_category='').iterator(chunk_size=500):
        ch.category = ch.raw_category
        ch.category_source = 'auto'
        batch.append(ch)
        if len(batch) >= 500:
            CardStatementCharge.objects.bulk_update(
                batch,
                ['category', 'category_source'],
            )
            batch.clear()
    if batch:
        CardStatementCharge.objects.bulk_update(
            batch,
            ['category', 'category_source'],
        )


class Migration(migrations.Migration):

    dependencies = [
        ('planner', '0009_smart_categorization'),
    ]

    operations = [
        migrations.RunPython(recategorize_forward, recategorize_backward),
    ]
