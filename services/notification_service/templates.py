"""Шаблоны писем. Для каждого события: кому (поле payload), тип уведомления, группа настроек, тема и текст."""
from ..common.money import D


def _fmt(payload):
    return {**payload}


# event_type -> (получатель в payload, тип, аудитория, функция(payload) -> (тема, текст))
def _min_volume(p):
    return (f"Минимум набран: «{p['title']}»",
            f"По закупке «{p['title']}» набрано {p['collectedQuantity']} при минимуме {p['minTotalQuantity']}. Можно закрывать набор.")


def _closed(p):
    return (f"Набор закрыт: «{p['title']}»",
            f"Набор по закупке «{p['title']}» завершён: {p['totalQuantity']} шт., участников {p['participantsCount']}, цена за единицу {p['unitPrice']['amount']} {p['unitPrice']['currency']}. Можно оформлять заказ.")


def _closing_failed(p):
    return ("Не удалось закрыть набор",
            f"Закрыть набор по закупке {p['purchaseId']} не удалось (причина: {p['reason']}). Закупка снова открыта, закрытие можно повторить.")


def _completed(p):
    return (f"Закупка завершена: «{p['title']}»", f"Товар выдан всем участникам, все оплаты учтены. Закупка «{p['title']}» завершена.")


def _cancelled_org(p):
    return (f"Закупка отменена: «{p['title']}»", f"Закупка «{p['title']}» отменена. Причина: {p['reason']}. {p.get('comment') or ''}".strip())


def _pickup(p):
    return (f"Можно забирать: «{p['purchaseTitle']}»", f"Ваш заказ «{p['purchaseTitle']}» ({p['quantity']} {p['unit']}) готов к выдаче. Место выдачи: {p['pickupLocation']}.")


def _cancelled_part(p):
    return (f"Закупка отменена: «{p['purchaseTitle']}»", f"Закупка «{p['purchaseTitle']}» отменена, ваше участие аннулировано.")


def _issued(p):
    return (f"Набор закрыт: ваша сумма за «{p['purchaseTitle']}»",
            f"Набор закрыт. Ваша предварительная сумма: {p['totalAmount']['amount']} {p['totalAmount']['currency']} (доставка будет добавлена после оформления заказа).")


def _finalized(p):
    return (f"Окончательная сумма за «{p['purchaseTitle']}»",
            f"Окончательная сумма к оплате: {p['totalAmount']['amount']} {p['totalAmount']['currency']}, в том числе доставка {p['deliveryShare']['amount']}.")


TEMPLATES = {
    "purchase.min-volume-reached": ("organizerId", "MIN_VOLUME_REACHED", "organizer", _min_volume),
    "purchase.recruitment-closed": ("organizerId", "RECRUITMENT_CLOSED", "organizer", _closed),
    "purchase.closing-failed": ("organizerId", "CLOSING_FAILED", "organizer", _closing_failed),
    "purchase.completed": ("organizerId", "PURCHASE_COMPLETED", "organizer", _completed),
    "purchase.cancelled": ("organizerId", "PURCHASE_CANCELLED_ORGANIZER", "organizer", _cancelled_org),
    "participation.pickup-ready": ("userId", "PICKUP_READY", "participant", _pickup),
    "participation.cancelled": ("userId", "PURCHASE_CANCELLED_PARTICIPANT", "participant", _cancelled_part),
    "settlement.charge-issued": ("userId", "CHARGE_ISSUED", "participant", _issued),
    "settlement.charge-finalized": ("userId", "CHARGE_FINALIZED", "participant", _finalized),
}
