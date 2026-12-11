"""Деньги и количество: вычисления на Decimal, наружу - строки с двумя знаками и числа."""
from decimal import Decimal, ROUND_HALF_UP, ROUND_FLOOR

CENT = Decimal("0.01")


def D(value) -> Decimal:
    if isinstance(value, Decimal):
        return value
    if isinstance(value, float):
        return Decimal(repr(value))
    return Decimal(str(value))


def round_money(value) -> Decimal:
    return D(value).quantize(CENT, rounding=ROUND_HALF_UP)


def money(amount, currency="RUB") -> dict:
    return {"amount": format(round_money(amount), "f"), "currency": currency}


def amount_of(m: dict) -> Decimal:
    return D(m["amount"])


def qty_json(value):
    """Количество для JSON: целое число, если дробной части нет."""
    v = D(value)
    return int(v) if v == v.to_integral_value() else float(v)


def is_multiple(value: Decimal, step: Decimal) -> bool:
    return step > 0 and (value / step) == (value / step).to_integral_value()


def tier_price(total: Decimal, wholesale: dict, tiers: list) -> dict:
    """Цена за единицу при наборе total: цена старшей ступени, у которой fromTotalQuantity <= total, иначе оптовая."""
    price, best = wholesale, None
    for t in tiers or []:
        start = D(t["fromTotalQuantity"])
        if start <= total and (best is None or start > best):
            best, price = start, t["unitPrice"]
    return price


def next_tier(total: Decimal, tiers: list):
    higher = [t for t in (tiers or []) if D(t["fromTotalQuantity"]) > total]
    return min(higher, key=lambda t: D(t["fromTotalQuantity"])) if higher else None


def distribute_delivery(delivery, quantities: list) -> list:
    """Делит стоимость доставки пропорционально количеству.

    Доли округляются вниз до копейки, остаток копеек раздаётся по одной копейке участникам с наибольшим
    дробным остатком (метод наибольших остатков), поэтому сумма долей точно равна стоимости доставки.
    """
    delivery = round_money(delivery)
    total = sum((D(q) for q in quantities), Decimal(0))
    if total <= 0 or not quantities:
        return [Decimal("0.00") for _ in quantities]
    raw = [delivery * D(q) / total for q in quantities]
    floors = [r.quantize(CENT, rounding=ROUND_FLOOR) for r in raw]
    left = int(((delivery - sum(floors, Decimal(0))) / CENT).to_integral_value())
    order = sorted(range(len(raw)), key=lambda i: (raw[i] - floors[i], D(quantities[i])), reverse=True)
    for i in order[:left]:
        floors[i] += CENT
    return floors
