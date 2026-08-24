def without_transfers(queryset):
    """Drop money that only moved between the household's own accounts.

    The transaction stays in the ledger and in the account balance, because the
    money really did leave that account. What it must not do is count as
    spending: a statement full of transfers would report more spent than earned
    and the panel would stop being believable.
    """
    return queryset.exclude(category__is_transfer=True)
