"""Money is stored as whole paise. Floats are never used."""


def pct(amount: int, basis_points: int) -> int:
    """Percentage of an amount, rounded half up. 1000 basis points = 10%."""
    return (amount * basis_points + 5_000) // 10_000


def inr(paise: int) -> str:
    """Format paise with Indian digit grouping: 12499900 -> ₹1,24,999.00"""
    rupees, rest = divmod(paise, 100)
    digits = str(rupees)
    head, tail = digits[:-3], digits[-3:]
    groups = []
    while head:
        groups.insert(0, head[-2:])
        head = head[:-2]
    return f"₹{','.join(groups + [tail])}.{rest:02d}"
