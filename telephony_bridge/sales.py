"""Gemini uchun qo'ng'iroq konteksti bilan chegaralangan savdo amallari."""

from dataclasses import dataclass, field
from uuid import UUID

from django.db import transaction

from apps.accounts.actors import Actor
from apps.catalog.models import Unit
from apps.catalog.selectors import search_products
from apps.common.constants import ChannelKind
from apps.common.phone import InvalidPhoneNumberError, normalize_phone
from apps.customers.models import Customer
from apps.customers.services import resolve_or_create_by_phone
from apps.inventory.selectors import describe_availability, get_availability_map
from apps.orders import services as orders

MAX_ITEMS = 10
MAX_QUANTITY = 1000
MAX_QUERY_LENGTH = 120


class InvalidToolInputError(ValueError):
    """Gemini yuborgan argument ruxsat etilgan shaklga mos kelmadi."""


@dataclass
class CallSales:
    """Bir qo'ng'iroq uchun katalog natijalari, mijoz va qoralama."""

    call_id: UUID
    caller_number: str
    customer: Customer | None = field(default=None, init=False)
    seen_products: set[int] = field(default_factory=set, init=False)
    draft: dict[str, object] | None = field(default=None, init=False)
    draft_items: dict[int, int] = field(default_factory=dict, init=False)

    def open(self) -> bool:
        """Raqam yashirin bo'lsa, katalog ishlaydi va qoralama yozilmaydi."""
        try:
            number = normalize_phone(self.caller_number)
        except InvalidPhoneNumberError:
            return True
        customer, _ = resolve_or_create_by_phone(
            Actor.system(trace_id=self.call_id.hex), raw_phone=number
        )
        if customer.is_blacklisted or not customer.is_active:
            return False
        self.customer = customer
        return True

    def search(self, query: object) -> dict[str, object]:
        """Ommaviy katalog maydonlari va ruxsat etilgan qoldiq xabarini qaytaradi."""
        if not isinstance(query, str) or not 1 <= len(query.strip()) <= MAX_QUERY_LENGTH:
            raise InvalidToolInputError("Mahsulot nomini qisqa va aniq kiriting.")

        matches = search_products(query)
        availability = get_availability_map([match.product_id for match in matches])
        self.seen_products.update(match.product_id for match in matches)
        return {
            "products": [
                {
                    "product_id": match.product_id,
                    "name": match.name,
                    "sku": match.sku,
                    "price": str(match.price),
                    "unit": str(Unit(match.unit).label),
                    "availability": describe_availability(
                        availability.get(match.product_id, 0)
                    ).message,
                }
                for match in matches
            ]
        }

    def create_draft(self, items: object) -> dict[str, object]:
        """Tanlangan mahsulotlar va qoralama bitta tranzaksiyada yoziladi."""
        if self.customer is None:
            return {
                "error": (
                    "Raqam ko'rinmadi. Qoralama uchun raqam ko'rinadigan holda "
                    "qayta qo'ng'iroq qiling."
                )
            }

        quantities = self._draft_quantities(items)
        if self.draft is not None:
            if self.draft_items == quantities:
                return self.draft
            return {
                "error": "Bu qo'ng'iroqda qoralama avval saqlangan.",
                "draft": self.draft,
            }

        actor = Actor.ai(
            customer_id=self.customer.pk,
            conversation_id=self.call_id.int & ((1 << 63) - 1),
            channel=ChannelKind.VOICE,
            trace_id=self.call_id.hex,
        )
        with transaction.atomic():
            order = orders.create_draft(
                actor, customer=self.customer, source_channel=ChannelKind.VOICE
            )
            for product_id, quantity in quantities.items():
                orders.add_line(actor, order_id=order.pk, product_id=product_id, quantity=quantity)
            order.refresh_from_db(fields=["total_amount"])

        self.draft = {"draft_id": order.pk, "status": "DRAFT", "total": str(order.total_amount)}
        self.draft_items = quantities
        return self.draft

    def _draft_quantities(self, items: object) -> dict[int, int]:
        if not isinstance(items, list) or not 1 <= len(items) <= MAX_ITEMS:
            raise InvalidToolInputError(
                f"Qoralama uchun 1 tadan {MAX_ITEMS} tagacha mahsulot tanlang."
            )

        quantities: dict[int, int] = {}
        for item in items:
            if not isinstance(item, dict) or set(item) != {"product_id", "quantity"}:
                raise InvalidToolInputError("Har mahsulot uchun identifikator va miqdor kerak.")
            product_id, quantity = item["product_id"], item["quantity"]
            if type(product_id) is not int or product_id not in self.seen_products:
                raise InvalidToolInputError("Avval mahsulotni katalogdan qidiring.")
            if type(quantity) is not int or not 1 <= quantity <= MAX_QUANTITY:
                raise InvalidToolInputError(
                    f"Miqdor 1 dan {MAX_QUANTITY} gacha butun son bo'lishi kerak."
                )
            if product_id in quantities:
                raise InvalidToolInputError(
                    "Har mahsulotni umumiy miqdori bilan bir marta kiriting."
                )
            quantities[product_id] = quantity
        return quantities
