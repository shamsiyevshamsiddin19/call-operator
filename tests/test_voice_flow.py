"""Mahalliy ovoz protokoli va PostgreSQL orqali M2 oqimi."""

import asyncio
import base64
import json
from uuid import UUID, uuid4

import pytest
from google import genai
from google.genai.types import FunctionCall
from websockets.asyncio.client import connect
from websockets.asyncio.server import ServerConnection, serve

from apps.accounts.actors import Actor
from apps.catalog.models import Product
from apps.common.constants import ChannelKind
from apps.common.exceptions import ActorNotPermittedError
from apps.customers.models import Customer
from apps.orders import services as orders
from apps.orders.models import Order, OrderStatus
from telephony_bridge.audio import (
    CALL_ID,
    FRAME_BYTES,
    HANGUP,
    PCM_8KHZ,
    packet,
    read_packet,
)
from telephony_bridge.gemini import GeminiLive, _tool_result
from telephony_bridge.sales import CallSales
from telephony_bridge.server import PhoneServer
from tests.factories import CustomerFactory

PHONE = "+998901234567"


async def simulated_gemini(connection: ServerConnection, *, product_id: int, query: str) -> None:
    """SDK bilan haqiqiy WebSocket aloqa, model javoblari esa testniki."""
    request = json.loads(await connection.recv())
    assert request["setup"]["model"] == "models/gemini-3.8-live"
    await connection.send(json.dumps({"setupComplete": {"sessionId": "test"}}))
    greeting = json.loads(await connection.recv())
    assert greeting["realtime_input"]["text"]
    incoming = json.loads(await connection.recv())
    assert incoming["realtime_input"]["audio"]["mime_type"] == "audio/pcm;rate=16000"

    products = await model_tool(connection, "search_products", {"query": query}, "search")
    first = products["products"]
    assert isinstance(first, list)
    assert first[0]["product_id"] == product_id
    assert "cost_price" not in first[0]

    arguments: dict[str, object] = {"items": [{"product_id": product_id, "quantity": 2}]}
    draft = await model_tool(connection, "create_order_draft", arguments, "draft")
    assert draft["status"] == "DRAFT"
    assert await model_tool(connection, "create_order_draft", arguments, "repeat") == draft

    audio = base64.b64encode(b"\x01\x00" * 480).decode()
    await connection.send(
        json.dumps(
            {
                "serverContent": {
                    "modelTurn": {
                        "parts": [
                            {"inlineData": {"mimeType": "audio/pcm;rate=24000", "data": audio}}
                        ]
                    },
                    "turnComplete": True,
                }
            }
        )
    )


async def model_tool(
    connection: ServerConnection, name: str, args: dict[str, object], call_id: str
) -> dict[str, object]:
    await connection.send(
        json.dumps({"toolCall": {"functionCalls": [{"id": call_id, "name": name, "args": args}]}})
    )
    while True:
        message = json.loads(await connection.recv())
        if "tool_response" in message:
            break
    response = message["tool_response"]["functionResponses"][0]
    assert response["id"] == call_id
    assert response["name"] == name
    result: dict[str, object] = response["response"]
    return result


async def make_call(phone: PhoneServer) -> None:
    async with (
        await asyncio.start_server(phone.register, "127.0.0.1") as agi,
        await asyncio.start_server(phone.handle_audio, "127.0.0.1") as audio,
    ):
        agi_port = agi.sockets[0].getsockname()[1]
        reader, writer = await asyncio.open_connection("127.0.0.1", agi_port)
        writer.write(f"agi_network_script: call-operator\nagi_callerid: {PHONE}\n\n".encode())
        await writer.drain()
        setup = await reader.readline()
        call_id = UUID(setup.decode().split('"')[1])
        writer.write(b"200 result=1\n")
        await writer.drain()
        assert await reader.read() == b""
        writer.close()
        await writer.wait_closed()

        audio_port = audio.sockets[0].getsockname()[1]
        reader, writer = await asyncio.open_connection("127.0.0.1", audio_port)
        writer.write(packet(CALL_ID, call_id.bytes) + packet(PCM_8KHZ, b"\0" * 320) * 10)
        await writer.drain()
        kind, audio_frame = await read_packet(reader)
        assert kind == PCM_8KHZ
        assert len(audio_frame) == FRAME_BYTES
        assert any(audio_frame)
        writer.write(packet(HANGUP))
        await writer.drain()
        assert await read_packet(reader) == (HANGUP, b"")
        writer.close()
        await writer.wait_closed()

        reader, writer = await asyncio.open_connection("127.0.0.1", audio_port)
        writer.write(packet(CALL_ID, call_id.bytes))
        await writer.drain()
        assert await read_packet(reader) == (HANGUP, b"")
        writer.close()
        await writer.wait_closed()


@pytest.mark.django_db(transaction=True)
def test_incoming_call_searches_and_saves_draft(
    product: Product, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def model(connection: ServerConnection) -> None:
        await simulated_gemini(connection, product_id=product.pk, query=product.name)
        await connection.wait_closed()

    async def exchange() -> None:
        async with serve(model, "127.0.0.1", 0) as gemini:
            port = gemini.sockets[0].getsockname()[1]

            def connect_to_simulator(_url: str, **_kwargs: object) -> connect:
                return connect(f"ws://127.0.0.1:{port}")

            monkeypatch.setattr("google.genai.live.ws_connect", connect_to_simulator)
            client = genai.Client(api_key="test-key", vertexai=False)
            async with client.aio:
                await make_call(
                    PhoneServer(GeminiLive(client, "gemini-3.8-live", 500), max_calls=2)
                )

    async def scenario() -> None:
        await asyncio.wait_for(exchange(), timeout=10)

    CustomerFactory(primary_phone=PHONE)
    asyncio.run(scenario())

    draft = Order.objects.get()
    assert draft.customer.primary_phone == PHONE
    assert Customer.objects.filter(primary_phone=PHONE).count() == 1
    assert draft.status == OrderStatus.DRAFT
    assert draft.source_channel == ChannelKind.VOICE
    assert draft.total_amount == product.price * 2
    assert draft.lines.get().reserved_quantity == 0
    assert draft.customer.identities.filter(channel=ChannelKind.VOICE).exists()


@pytest.mark.django_db
def test_hidden_caller_can_search_but_cannot_create_draft(product: Product) -> None:
    sales = CallSales(uuid4(), "unknown")
    assert sales.open()
    assert sales.search(product.name)["products"]
    assert "error" in sales.create_draft([{"product_id": product.pk, "quantity": 1}])
    assert not Order.objects.exists()


@pytest.mark.django_db(transaction=True)
def test_draft_rolls_back_if_selected_product_is_archived(product: Product) -> None:
    sales = CallSales(uuid4(), PHONE)
    assert sales.open()
    sales.search(product.name)
    Product.objects.filter(pk=product.pk).update(is_active=False)
    call = FunctionCall(
        name="create_order_draft",
        args={"items": [{"product_id": product.pk, "quantity": 1}]},
    )
    assert "error" in _tool_result(sales, call)
    assert not Order.objects.exists()


@pytest.mark.django_db
def test_ai_cannot_create_or_add_lines_to_another_customers_draft(
    customer: Customer, product: Product, ai_actor: Actor
) -> None:
    other = CustomerFactory()
    assert other.pk != customer.pk
    with pytest.raises(ActorNotPermittedError):
        orders.create_draft(ai_actor, customer=other, source_channel=ChannelKind.VOICE)
    draft = orders.create_draft(Actor.system(), customer=other, source_channel=ChannelKind.VOICE)
    with pytest.raises(ActorNotPermittedError):
        orders.add_line(ai_actor, order_id=draft.pk, product_id=product.pk, quantity=1)
    assert not draft.lines.exists()
