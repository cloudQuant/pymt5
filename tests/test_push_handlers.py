"""Tests for the _PushHandlersMixin class.

Verifies callback registration, binary data parsing, caching behaviour,
and error-path handling for every push handler method.
"""

import struct
from unittest.mock import MagicMock, patch

from pymt5._push_handlers import _parse_trade_result_payload, _PushHandlersMixin
from pymt5.constants import (
    CMD_ACCOUNT_UPDATE_PUSH,
    CMD_BOOK_PUSH,
    CMD_GET_POSITIONS_ORDERS,
    CMD_LOGIN_STATUS_PUSH,
    CMD_SYMBOL_DETAILS_PUSH,
    CMD_SYMBOL_UPDATE_PUSH,
    CMD_TICK_PUSH,
    CMD_TRADE_RESULT_PUSH,
    CMD_TRADE_UPDATE_PUSH,
    PROP_F32,
    PROP_F64,
    PROP_I32,
    PROP_I64,
    PROP_U16,
    PROP_U32,
)
from pymt5.events import TradeResultEvent
from pymt5.protocol import SeriesCodec, get_series_size
from pymt5.schemas import (
    ACCOUNT_WEB_MAIN_SCHEMA,
    ORDER_SCHEMA,
    POSITION_SCHEMA,
    SYMBOL_DETAILS_SCHEMA,
    TRADE_RESULT_PUSH_6380_FIELD_NAMES,
    TRADE_RESULT_PUSH_6380_SCHEMA,
    TRADE_RESULT_PUSH_SCHEMA,
    TRADE_RESULT_RESPONSE_6380_FIELD_NAMES,
    TRADE_RESULT_RESPONSE_6380_SCHEMA,
    TRADE_RESULT_RESPONSE_SCHEMA,
)
from pymt5.transport import CommandResult
from pymt5.types import SymbolInfo

# ---------------------------------------------------------------------------
# MockClient: a minimal object that satisfies _PushHandlersMixin's interface
# ---------------------------------------------------------------------------


class MockClient(_PushHandlersMixin):
    def __init__(self) -> None:
        self.transport = MagicMock()
        self._symbols_by_id: dict[int, SymbolInfo] = {}
        self._tick_cache_by_id: dict = {}
        self._tick_cache_by_name: dict = {}
        self._tick_history_limit: int = 100
        self._max_tick_symbols: int = 0
        self._tick_history_by_id: dict = {}
        self._tick_history_by_name: dict = {}
        self._tick_history_access_order: list = []
        self._book_cache_by_id: dict = {}
        self._book_cache_by_name: dict = {}


# ---------------------------------------------------------------------------
# Helpers for building binary payloads
# ---------------------------------------------------------------------------


def _build_tick_body(
    symbol_id: int = 1,
    tick_time: int = 1700000000,
    fields: int = 0,
    bid: float = 1.1000,
    ask: float = 1.1002,
    last: float = 0.0,
    tick_volume: int = 10,
    time_ms_delta: int = 500,
    flags: int = 0,
) -> bytes:
    """Serialize a single tick record into binary bytes."""
    field_specs = [
        {"propType": PROP_U32, "propValue": symbol_id},
        {"propType": PROP_I32, "propValue": tick_time},
        {"propType": PROP_U32, "propValue": fields},
        {"propType": PROP_F64, "propValue": bid},
        {"propType": PROP_F64, "propValue": ask},
        {"propType": PROP_F64, "propValue": last},
        {"propType": PROP_I64, "propValue": tick_volume},
        {"propType": PROP_U32, "propValue": time_ms_delta},
        {"propType": PROP_U16, "propValue": flags},
    ]
    return SeriesCodec.serialize(field_specs)


def _build_position_body(count: int = 1) -> bytes:
    """Create a counted position payload (count header + N zero-filled records)."""
    pos_size = get_series_size(POSITION_SCHEMA)
    header = struct.pack("<I", count)
    return header + (b"\x00" * pos_size) * count


def _build_order_body(count: int = 1) -> bytes:
    """Create a counted order payload (count header + N zero-filled records)."""
    order_size = get_series_size(ORDER_SCHEMA)
    header = struct.pack("<I", count)
    return header + (b"\x00" * order_size) * count


def _build_positions_and_orders(pos_count: int = 1, order_count: int = 1) -> bytes:
    """Build a combined positions+orders body as sent by cmd=4 pushes."""
    return _build_position_body(pos_count) + _build_order_body(order_count)


def _build_book_body(
    symbol_id: int = 42,
    bid_count: int = 1,
    ask_count: int = 1,
    bid_price: float = 1.10,
    bid_volume: int = 100,
    ask_price: float = 1.11,
    ask_volume: int = 200,
) -> bytes:
    """Build a book push body with count header, book header, and levels."""
    # Count of symbol groups in this push
    count_header = struct.pack("<I", 1)

    # Book header for one symbol
    header_fields = [
        {"propType": PROP_U32, "propValue": symbol_id},
        {"propType": PROP_I32, "propValue": 0},
        {"propType": PROP_I32, "propValue": 0},
        {"propType": PROP_U32, "propValue": bid_count},
        {"propType": PROP_U32, "propValue": ask_count},
        {"propType": PROP_U16, "propValue": 0},
    ]
    header_data = SeriesCodec.serialize(header_fields)

    # Bid level
    bid_level = SeriesCodec.serialize(
        [
            {"propType": PROP_F64, "propValue": bid_price},
            {"propType": PROP_I64, "propValue": bid_volume},
        ]
    )

    # Ask level
    ask_level = SeriesCodec.serialize(
        [
            {"propType": PROP_F64, "propValue": ask_price},
            {"propType": PROP_I64, "propValue": ask_volume},
        ]
    )

    return count_header + header_data + bid_level + ask_level


def _build_account_body() -> bytes:
    """Build a minimal valid account response body matching ACCOUNT_WEB_MAIN_SCHEMA."""
    schema_with_values = []
    for field in ACCOUNT_WEB_MAIN_SCHEMA:
        prop_type = field["propType"]
        entry = dict(field)
        entry["propValue"] = 0
        if prop_type == PROP_F64:
            entry["propValue"] = 0.0
        schema_with_values.append(entry)
    return SeriesCodec.serialize(schema_with_values)


def _build_symbol_details_body(symbol_id: int = 42) -> bytes:
    """Build a single symbol details record for cmd=17."""
    schema_with_values = []
    for i, field in enumerate(SYMBOL_DETAILS_SCHEMA):
        entry = dict(field)
        if i == 0:
            entry["propValue"] = symbol_id
        elif field["propType"] == PROP_F64:
            entry["propValue"] = 0.0
        else:
            entry["propValue"] = 0
        schema_with_values.append(entry)
    return SeriesCodec.serialize(schema_with_values)


def _build_trade_result_push_body() -> bytes:
    """Build a trade result push body (action + response)."""
    action_fields = []
    for field in TRADE_RESULT_PUSH_SCHEMA:
        entry = dict(field)
        entry["propValue"] = 0
        if field["propType"] == PROP_F64:
            entry["propValue"] = 0.0
        action_fields.append(entry)
    action_data = SeriesCodec.serialize(action_fields)

    resp_fields = []
    for field in TRADE_RESULT_RESPONSE_SCHEMA:
        entry = dict(field)
        entry["propValue"] = 0
        if field["propType"] == PROP_F64:
            entry["propValue"] = 0.0
        resp_fields.append(entry)
    resp_data = SeriesCodec.serialize(resp_fields)

    return action_data + resp_data


def _serialize_named(schema: list, field_names: list, values: dict) -> bytes:
    """Serialize one named record body; float fields default to 0.0, others to 0."""
    fields = []
    for name, field in zip(field_names, schema):
        entry = dict(field)
        entry["propValue"] = values.get(name, 0.0 if field["propType"] in (PROP_F32, PROP_F64) else 0)
        fields.append(entry)
    return SeriesCodec.serialize(fields)


def _build_trade_result_push_body_6380() -> bytes:
    """Build a build-6380 trade result push body with known field values.

    Synthetic values in the ranges seen in captured build-6380 execution
    frames: retcode 10009, volume 1000000 (0.01 lot wire scale), distinct
    price/bid/ask so offset swaps cannot pass, and a comment tag
    ``cap123b`` that the legacy layout would truncate. Only asserted
    fields carry values.
    """
    action_data = _serialize_named(
        TRADE_RESULT_PUSH_6380_SCHEMA,
        TRADE_RESULT_PUSH_6380_FIELD_NAMES,
        {"trade_symbol": "XAUUSD", "comment": "cap123b"},
    )
    resp_data = _serialize_named(
        TRADE_RESULT_RESPONSE_6380_SCHEMA,
        TRADE_RESULT_RESPONSE_6380_FIELD_NAMES,
        {
            "retcode": 10009,
            "trade_order": 123456789,
            "volume": 1000000,
            "price": 3690.5,
            "bid": 3690.25,
            "ask": 3691.75,
            "comment": "done123",
        },
    )
    return action_data + resp_data


def _build_trade_result_push_body_6380_golden() -> bytes:
    """Build a build-6380 body from explicit wire offsets (struct only).

    Independent of the schemas under test: every value is packed at the
    absolute offset observed in captured build-6380 frames, with
    distinct values per field so offset swaps cannot pass silently.
    """
    body = bytearray(380)
    struct.pack_into("<I", body, 8, 3)  # trade_action
    body[12:76] = "XAUUSD".encode("utf-16-le").ljust(64, b"\x00")
    struct.pack_into("<Q", body, 76, 1000000)  # trade_volume
    struct.pack_into("<I", body, 84, 2)  # digits
    struct.pack_into("<Q", body, 88, 111222333)  # action trade_order
    struct.pack_into("<d", body, 132, 3680.0)  # price_sl
    struct.pack_into("<d", body, 140, 3700.0)  # price_tp
    struct.pack_into("<Q", body, 148, 100)  # deviation
    struct.pack_into("<f", body, 164, 1.5)  # price_bottom slot (4 bytes)
    body[168:232] = "gold6380".encode("utf-16-le").ljust(64, b"\x00")
    struct.pack_into("<Q", body, 232, 111222333)  # trade_position
    struct.pack_into("<Q", body, 240, 424242)  # response wire_field_0
    struct.pack_into("<I", body, 252, 10009)  # retcode
    struct.pack_into("<Q", body, 256, 777001)  # response wire_field_2
    struct.pack_into("<Q", body, 264, 444555666)  # response trade_order
    struct.pack_into("<Q", body, 272, 1000000)  # volume
    struct.pack_into("<d", body, 280, 3690.5)  # price
    struct.pack_into("<d", body, 292, 3690.25)  # bid
    struct.pack_into("<d", body, 300, 3691.75)  # ask
    body[308:372] = "done6380".encode("utf-16-le").ljust(64, b"\x00")
    return bytes(body)


# ---------------------------------------------------------------------------
# on_tick
# ---------------------------------------------------------------------------


class TestOnTick:
    def test_callback_receives_parsed_ticks(self) -> None:
        client = MockClient()
        client._symbols_by_id[1] = SymbolInfo(name="EURUSD", symbol_id=1, digits=5)
        callback = MagicMock()

        client.on_tick(callback)

        # Capture the internal handler that was registered with transport.on
        client.transport.on.assert_called_once()
        assert client.transport.on.call_args[0][0] == CMD_TICK_PUSH
        handler = client.transport.on.call_args[0][1]

        body = _build_tick_body(symbol_id=1, bid=1.12345, ask=1.12350)
        result = CommandResult(command=CMD_TICK_PUSH, code=0, body=body)
        handler(result)

        callback.assert_called_once()
        ticks = callback.call_args[0][0]
        assert len(ticks) == 1
        assert ticks[0]["symbol_id"] == 1
        assert ticks[0]["symbol"] == "EURUSD"
        assert abs(ticks[0]["bid"] - 1.12345) < 1e-9
        assert abs(ticks[0]["ask"] - 1.12350) < 1e-9

    def test_callback_normalizes_integer_scaled_tick_prices_using_symbol_digits(self) -> None:
        client = MockClient()
        client._symbols_by_id[1] = SymbolInfo(name="XAUUSD", symbol_id=1, digits=2)
        callback = MagicMock()

        client.on_tick(callback)
        handler = client.transport.on.call_args[0][1]

        body = _build_tick_body(symbol_id=1, bid=474267.0, ask=474268.0, last=474267.0)
        result = CommandResult(command=CMD_TICK_PUSH, code=0, body=body)
        handler(result)

        callback.assert_called_once()
        ticks = callback.call_args[0][0]
        assert len(ticks) == 1
        assert ticks[0]["symbol"] == "XAUUSD"
        assert ticks[0]["bid"] == 4742.67
        assert ticks[0]["ask"] == 4742.68
        assert ticks[0]["last"] == 4742.67

    def test_callback_normalizes_integer_scaled_sub_one_forex_pairs(self) -> None:
        client = MockClient()
        client._symbols_by_id[1] = SymbolInfo(name="AUDUSD", symbol_id=1, digits=5)
        callback = MagicMock()

        client.on_tick(callback)
        handler = client.transport.on.call_args[0][1]

        body = _build_tick_body(symbol_id=1, bid=63220.0, ask=63225.0, last=63222.0)
        result = CommandResult(command=CMD_TICK_PUSH, code=0, body=body)
        handler(result)

        callback.assert_called_once()
        ticks = callback.call_args[0][0]
        assert len(ticks) == 1
        assert ticks[0]["symbol"] == "AUDUSD"
        assert ticks[0]["bid"] == 0.6322
        assert ticks[0]["ask"] == 0.63225
        assert ticks[0]["last"] == 0.63222

    def test_cache_normalizes_integer_scaled_sub_one_forex_pairs(self) -> None:
        client = MockClient()
        client._symbols_by_id[1] = SymbolInfo(name="EURGBP", symbol_id=1, digits=5)

        body = _build_tick_body(symbol_id=1, bid=85620.0, ask=85625.0, last=85622.0)
        result = CommandResult(command=CMD_TICK_PUSH, code=0, body=body)
        client._cache_tick_push(result)

        assert client._tick_cache_by_id[1]["bid"] == 0.8562
        assert client._tick_cache_by_id[1]["ask"] == 0.85625
        assert client._tick_cache_by_id[1]["last"] == 0.85622

    def test_callback_normalizes_half_pip_fractional_values(self) -> None:
        """Half-pip values like 87154.5 must be normalized to 0.871545."""
        client = MockClient()
        client._symbols_by_id[1] = SymbolInfo(name="EURGBP", symbol_id=1, digits=5)
        callback = MagicMock()

        client.on_tick(callback)
        handler = client.transport.on.call_args[0][1]

        body = _build_tick_body(symbol_id=1, bid=87154.5, ask=87159.5, last=0.0)
        result = CommandResult(command=CMD_TICK_PUSH, code=0, body=body)
        handler(result)

        callback.assert_called_once()
        ticks = callback.call_args[0][0]
        assert len(ticks) == 1
        assert abs(ticks[0]["bid"] - 0.871545) < 1e-9
        assert abs(ticks[0]["ask"] - 0.871595) < 1e-9

    def test_callback_normalizes_half_pip_jpy_pairs(self) -> None:
        """JPY pair half-pip values like 150234.5 must be normalized to 150.2345."""
        client = MockClient()
        client._symbols_by_id[1] = SymbolInfo(name="USDJPY", symbol_id=1, digits=3)
        callback = MagicMock()

        client.on_tick(callback)
        handler = client.transport.on.call_args[0][1]

        body = _build_tick_body(symbol_id=1, bid=150234.5, ask=150239.5, last=0.0)
        result = CommandResult(command=CMD_TICK_PUSH, code=0, body=body)
        handler(result)

        callback.assert_called_once()
        ticks = callback.call_args[0][0]
        assert len(ticks) == 1
        assert abs(ticks[0]["bid"] - 150.2345) < 1e-9
        assert abs(ticks[0]["ask"] - 150.2395) < 1e-9

    def test_already_normalized_forex_prices_unchanged(self) -> None:
        """Properly formatted forex prices should pass through unchanged."""
        client = MockClient()
        client._symbols_by_id[1] = SymbolInfo(name="EURGBP", symbol_id=1, digits=5)
        callback = MagicMock()

        client.on_tick(callback)
        handler = client.transport.on.call_args[0][1]

        body = _build_tick_body(symbol_id=1, bid=0.87154, ask=0.87159, last=0.0)
        result = CommandResult(command=CMD_TICK_PUSH, code=0, body=body)
        handler(result)

        callback.assert_called_once()
        ticks = callback.call_args[0][0]
        assert abs(ticks[0]["bid"] - 0.87154) < 1e-9
        assert abs(ticks[0]["ask"] - 0.87159) < 1e-9

    def test_partial_tick_update_carries_forward_cached_bid(self) -> None:
        """When bid=0.0 (unchanged), the cached bid should be carried forward."""
        client = MockClient()
        client._symbols_by_id[1] = SymbolInfo(name="EURUSD", symbol_id=1, digits=5)
        # Seed cache with a previous tick
        client._tick_cache_by_id[1] = {"bid": 1.12345, "ask": 1.12350, "last": 0.0}
        callback = MagicMock()

        client.on_tick(callback)
        handler = client.transport.on.call_args[0][1]

        # New tick: only ask changed, bid=0.0 means "unchanged"
        body = _build_tick_body(symbol_id=1, bid=0.0, ask=1.12360, last=0.0)
        result = CommandResult(command=CMD_TICK_PUSH, code=0, body=body)
        handler(result)

        callback.assert_called_once()
        ticks = callback.call_args[0][0]
        assert abs(ticks[0]["bid"] - 1.12345) < 1e-9  # carried from cache
        assert abs(ticks[0]["ask"] - 1.12360) < 1e-9  # new value

    def test_partial_tick_update_carries_forward_cached_ask(self) -> None:
        """When ask=0.0 (unchanged), the cached ask should be carried forward."""
        client = MockClient()
        client._symbols_by_id[1] = SymbolInfo(name="EURUSD", symbol_id=1, digits=5)
        client._tick_cache_by_id[1] = {"bid": 1.12345, "ask": 1.12350, "last": 0.0}
        callback = MagicMock()

        client.on_tick(callback)
        handler = client.transport.on.call_args[0][1]

        # New tick: only bid changed, ask=0.0 means "unchanged"
        body = _build_tick_body(symbol_id=1, bid=1.12348, ask=0.0, last=0.0)
        result = CommandResult(command=CMD_TICK_PUSH, code=0, body=body)
        handler(result)

        callback.assert_called_once()
        ticks = callback.call_args[0][0]
        assert abs(ticks[0]["bid"] - 1.12348) < 1e-9  # new value
        assert abs(ticks[0]["ask"] - 1.12350) < 1e-9  # carried from cache

    def test_cache_merges_partial_tick_updates(self) -> None:
        """_cache_tick_push should merge partial ticks with the cache."""
        client = MockClient()
        client._symbols_by_id[1] = SymbolInfo(name="EURUSD", symbol_id=1, digits=5)

        # First tick: both bid and ask populated
        body1 = _build_tick_body(symbol_id=1, bid=1.12345, ask=1.12350, last=0.0)
        client._cache_tick_push(CommandResult(command=CMD_TICK_PUSH, code=0, body=body1))
        assert abs(client._tick_cache_by_id[1]["bid"] - 1.12345) < 1e-9
        assert abs(client._tick_cache_by_id[1]["ask"] - 1.12350) < 1e-9

        # Second tick: only ask updated, bid=0 means unchanged
        body2 = _build_tick_body(symbol_id=1, bid=0.0, ask=1.12355, last=0.0)
        client._cache_tick_push(CommandResult(command=CMD_TICK_PUSH, code=0, body=body2))
        assert abs(client._tick_cache_by_id[1]["bid"] - 1.12345) < 1e-9  # kept
        assert abs(client._tick_cache_by_id[1]["ask"] - 1.12355) < 1e-9  # updated

        # Third tick: only bid updated, ask=0 means unchanged
        body3 = _build_tick_body(symbol_id=1, bid=1.12348, ask=0.0, last=0.0)
        client._cache_tick_push(CommandResult(command=CMD_TICK_PUSH, code=0, body=body3))
        assert abs(client._tick_cache_by_id[1]["bid"] - 1.12348) < 1e-9  # updated
        assert abs(client._tick_cache_by_id[1]["ask"] - 1.12355) < 1e-9  # kept

    def test_no_cache_first_tick_zeros_remain(self) -> None:
        """Without a cached tick, zero prices stay zero (no data to carry)."""
        client = MockClient()
        client._symbols_by_id[1] = SymbolInfo(name="EURUSD", symbol_id=1, digits=5)
        callback = MagicMock()

        client.on_tick(callback)
        handler = client.transport.on.call_args[0][1]

        body = _build_tick_body(symbol_id=1, bid=1.12345, ask=0.0, last=0.0)
        result = CommandResult(command=CMD_TICK_PUSH, code=0, body=body)
        handler(result)

        ticks = callback.call_args[0][0]
        assert abs(ticks[0]["bid"] - 1.12345) < 1e-9
        assert ticks[0]["ask"] == 0.0  # no cached value to carry

    def test_multiple_ticks_in_single_push(self) -> None:
        client = MockClient()
        client._symbols_by_id[1] = SymbolInfo(name="EURUSD", symbol_id=1, digits=5)
        client._symbols_by_id[2] = SymbolInfo(name="GBPUSD", symbol_id=2, digits=5)
        callback = MagicMock()

        client.on_tick(callback)
        handler = client.transport.on.call_args[0][1]

        body = _build_tick_body(symbol_id=1, bid=1.1) + _build_tick_body(symbol_id=2, bid=1.3)
        result = CommandResult(command=CMD_TICK_PUSH, code=0, body=body)
        handler(result)

        callback.assert_called_once()
        ticks = callback.call_args[0][0]
        assert len(ticks) == 2
        assert ticks[0]["symbol"] == "EURUSD"
        assert ticks[1]["symbol"] == "GBPUSD"

    def test_malformed_body_logs_error_no_callback(self) -> None:
        client = MockClient()
        callback = MagicMock()

        client.on_tick(callback)
        handler = client.transport.on.call_args[0][1]

        # Body too short to parse even one tick
        result = CommandResult(command=CMD_TICK_PUSH, code=0, body=b"\x01\x02")
        handler(result)

        # Empty body returns empty list, callback IS called with []
        # But a truly malformed body that causes parse_at to fail is different.
        # With b"\x01\x02" the count is 0 (2 < tick_size), so callback gets []
        callback.assert_called_once_with([])

    def test_empty_body_calls_callback_with_empty_list(self) -> None:
        client = MockClient()
        callback = MagicMock()

        client.on_tick(callback)
        handler = client.transport.on.call_args[0][1]

        result = CommandResult(command=CMD_TICK_PUSH, code=0, body=b"")
        handler(result)

        callback.assert_called_once_with([])

    def test_tick_without_symbol_mapping(self) -> None:
        """Tick for an unknown symbol_id should still parse but lack 'symbol' key."""
        client = MockClient()
        callback = MagicMock()

        client.on_tick(callback)
        handler = client.transport.on.call_args[0][1]

        body = _build_tick_body(symbol_id=999)
        result = CommandResult(command=CMD_TICK_PUSH, code=0, body=body)
        handler(result)

        callback.assert_called_once()
        ticks = callback.call_args[0][0]
        assert len(ticks) == 1
        assert ticks[0]["symbol_id"] == 999
        assert "symbol" not in ticks[0]

    def test_returns_internal_handler(self) -> None:
        client = MockClient()
        callback = MagicMock()
        handler = client.on_tick(callback)
        assert handler is not None
        assert callable(handler)


# ---------------------------------------------------------------------------
# on_position_update
# ---------------------------------------------------------------------------


class TestOnPositionUpdate:
    def test_callback_receives_parsed_positions(self) -> None:
        client = MockClient()
        callback = MagicMock()

        client.on_position_update(callback)
        client.transport.on.assert_called_once()
        assert client.transport.on.call_args[0][0] == CMD_GET_POSITIONS_ORDERS
        handler = client.transport.on.call_args[0][1]

        body = _build_position_body(count=2)
        result = CommandResult(command=CMD_GET_POSITIONS_ORDERS, code=0, body=body)
        handler(result)

        callback.assert_called_once()
        positions = callback.call_args[0][0]
        assert len(positions) == 2

    def test_empty_body_returns_empty_list(self) -> None:
        client = MockClient()
        callback = MagicMock()

        client.on_position_update(callback)
        handler = client.transport.on.call_args[0][1]

        result = CommandResult(command=CMD_GET_POSITIONS_ORDERS, code=0, body=b"")
        handler(result)

        callback.assert_called_once_with([])

    def test_malformed_body_logs_error(self) -> None:
        client = MockClient()
        callback = MagicMock()

        client.on_position_update(callback)
        handler = client.transport.on.call_args[0][1]

        # count=1000 but not enough data for records => parse returns []
        body = struct.pack("<I", 1000) + b"\x00" * 10
        result = CommandResult(command=CMD_GET_POSITIONS_ORDERS, code=0, body=body)
        handler(result)

        # _parse_counted_records handles short body by breaking out of loop
        callback.assert_called_once_with([])


# ---------------------------------------------------------------------------
# on_order_update
# ---------------------------------------------------------------------------


class TestOnOrderUpdate:
    def test_callback_receives_parsed_orders(self) -> None:
        client = MockClient()
        callback = MagicMock()

        client.on_order_update(callback)
        client.transport.on.assert_called_once()
        assert client.transport.on.call_args[0][0] == CMD_GET_POSITIONS_ORDERS
        handler = client.transport.on.call_args[0][1]

        body = _build_positions_and_orders(pos_count=1, order_count=2)
        result = CommandResult(command=CMD_GET_POSITIONS_ORDERS, code=0, body=body)
        handler(result)

        callback.assert_called_once()
        orders = callback.call_args[0][0]
        assert len(orders) == 2

    def test_empty_body_returns_empty_orders(self) -> None:
        client = MockClient()
        callback = MagicMock()

        client.on_order_update(callback)
        handler = client.transport.on.call_args[0][1]

        result = CommandResult(command=CMD_GET_POSITIONS_ORDERS, code=0, body=b"")
        handler(result)

        callback.assert_called_once_with([])

    def test_malformed_body_logs_error_no_callback(self) -> None:
        client = MockClient()
        callback = MagicMock()

        client.on_order_update(callback)
        handler = client.transport.on.call_args[0][1]

        # Very short body that will cause struct.unpack_from to fail
        result = CommandResult(command=CMD_GET_POSITIONS_ORDERS, code=0, body=b"\x01")
        handler(result)

        # Body is too short for struct.unpack_from("<I", body, 0) => struct.error
        callback.assert_not_called()


# ---------------------------------------------------------------------------
# on_trade_update (combined positions + orders)
# ---------------------------------------------------------------------------


class TestOnTradeUpdate:
    def test_callback_receives_positions_and_orders(self) -> None:
        client = MockClient()
        callback = MagicMock()

        client.on_trade_update(callback)
        client.transport.on.assert_called_once()
        assert client.transport.on.call_args[0][0] == CMD_GET_POSITIONS_ORDERS
        handler = client.transport.on.call_args[0][1]

        body = _build_positions_and_orders(pos_count=1, order_count=2)
        result = CommandResult(command=CMD_GET_POSITIONS_ORDERS, code=0, body=body)
        handler(result)

        callback.assert_called_once()
        data = callback.call_args[0][0]
        assert "positions" in data
        assert "orders" in data
        assert len(data["positions"]) == 1
        assert len(data["orders"]) == 2

    def test_empty_body_returns_empty_collections(self) -> None:
        client = MockClient()
        callback = MagicMock()

        client.on_trade_update(callback)
        handler = client.transport.on.call_args[0][1]

        result = CommandResult(command=CMD_GET_POSITIONS_ORDERS, code=0, body=b"")
        handler(result)

        callback.assert_called_once()
        data = callback.call_args[0][0]
        assert data["positions"] == []
        assert data["orders"] == []

    def test_malformed_body_logs_error(self) -> None:
        client = MockClient()
        callback = MagicMock()

        client.on_trade_update(callback)
        handler = client.transport.on.call_args[0][1]

        # 1-byte body triggers struct.error in on_trade_update (struct.unpack_from("<I", body, 0))
        result = CommandResult(command=CMD_GET_POSITIONS_ORDERS, code=0, body=b"\x01")
        handler(result)

        callback.assert_not_called()


# ---------------------------------------------------------------------------
# on_symbol_update
# ---------------------------------------------------------------------------


class TestOnSymbolUpdate:
    def test_callback_passed_directly_to_transport(self) -> None:
        client = MockClient()
        callback = MagicMock()

        returned = client.on_symbol_update(callback)

        client.transport.on.assert_called_once_with(CMD_SYMBOL_UPDATE_PUSH, callback)
        assert returned is callback

    def test_callback_receives_raw_command_result(self) -> None:
        client = MockClient()
        callback = MagicMock()

        client.on_symbol_update(callback)

        # Since callback is passed directly, just verify transport.on was called correctly
        client.transport.on.assert_called_once_with(CMD_SYMBOL_UPDATE_PUSH, callback)


# ---------------------------------------------------------------------------
# on_account_update
# ---------------------------------------------------------------------------


class TestOnAccountUpdate:
    def test_callback_receives_parsed_account_data(self) -> None:
        client = MockClient()
        callback = MagicMock()

        client.on_account_update(callback)
        client.transport.on.assert_called_once()
        assert client.transport.on.call_args[0][0] == CMD_ACCOUNT_UPDATE_PUSH
        handler = client.transport.on.call_args[0][1]

        body = _build_account_body()
        result = CommandResult(command=CMD_ACCOUNT_UPDATE_PUSH, code=0, body=body)
        handler(result)

        callback.assert_called_once()
        data = callback.call_args[0][0]
        assert isinstance(data, dict)
        # Verify some expected keys from _parse_account_response
        assert "balance" in data
        assert "credit" in data

    def test_empty_body_returns_empty_dict(self) -> None:
        client = MockClient()
        callback = MagicMock()

        client.on_account_update(callback)
        handler = client.transport.on.call_args[0][1]

        result = CommandResult(command=CMD_ACCOUNT_UPDATE_PUSH, code=0, body=b"")
        handler(result)

        callback.assert_called_once_with({})

    def test_short_body_returns_empty_dict(self) -> None:
        client = MockClient()
        callback = MagicMock()

        client.on_account_update(callback)
        handler = client.transport.on.call_args[0][1]

        result = CommandResult(command=CMD_ACCOUNT_UPDATE_PUSH, code=0, body=b"\x01\x02\x03")
        handler(result)

        callback.assert_called_once_with({})


# ---------------------------------------------------------------------------
# on_login_status
# ---------------------------------------------------------------------------


class TestOnLoginStatus:
    def test_callback_passed_directly_to_transport(self) -> None:
        client = MockClient()
        callback = MagicMock()

        returned = client.on_login_status(callback)

        client.transport.on.assert_called_once_with(CMD_LOGIN_STATUS_PUSH, callback)
        assert returned is callback


# ---------------------------------------------------------------------------
# on_book_update
# ---------------------------------------------------------------------------


class TestOnBookUpdate:
    def test_callback_receives_parsed_book_entries(self) -> None:
        client = MockClient()
        client._symbols_by_id[42] = SymbolInfo(name="EURUSD", symbol_id=42, digits=5)
        callback = MagicMock()

        client.on_book_update(callback)
        client.transport.on.assert_called_once()
        assert client.transport.on.call_args[0][0] == CMD_BOOK_PUSH
        handler = client.transport.on.call_args[0][1]

        body = _build_book_body(symbol_id=42, bid_price=1.10, ask_price=1.11)
        result = CommandResult(command=CMD_BOOK_PUSH, code=0, body=body)
        handler(result)

        callback.assert_called_once()
        entries = callback.call_args[0][0]
        assert len(entries) == 1
        assert entries[0]["symbol_id"] == 42
        assert entries[0]["symbol"] == "EURUSD"
        assert len(entries[0]["bids"]) == 1
        assert len(entries[0]["asks"]) == 1
        assert abs(entries[0]["bids"][0]["price"] - 1.10) < 1e-9
        assert abs(entries[0]["asks"][0]["price"] - 1.11) < 1e-9

    def test_empty_body_returns_empty_list(self) -> None:
        client = MockClient()
        callback = MagicMock()

        client.on_book_update(callback)
        handler = client.transport.on.call_args[0][1]

        result = CommandResult(command=CMD_BOOK_PUSH, code=0, body=b"")
        handler(result)

        callback.assert_called_once_with([])

    def test_malformed_body_logs_error(self) -> None:
        client = MockClient()
        callback = MagicMock()

        client.on_book_update(callback)
        handler = client.transport.on.call_args[0][1]

        # count=100 but no data for headers/levels => returns empty entries
        body = struct.pack("<I", 100) + b"\x00" * 2
        result = CommandResult(command=CMD_BOOK_PUSH, code=0, body=body)
        handler(result)

        callback.assert_called_once_with([])

    def test_book_without_symbol_mapping(self) -> None:
        client = MockClient()
        callback = MagicMock()

        client.on_book_update(callback)
        handler = client.transport.on.call_args[0][1]

        body = _build_book_body(symbol_id=999)
        result = CommandResult(command=CMD_BOOK_PUSH, code=0, body=body)
        handler(result)

        callback.assert_called_once()
        entries = callback.call_args[0][0]
        assert len(entries) == 1
        assert entries[0]["symbol_id"] == 999
        assert "symbol" not in entries[0]


# ---------------------------------------------------------------------------
# on_symbol_details
# ---------------------------------------------------------------------------


class TestOnSymbolDetails:
    def test_callback_receives_parsed_details(self) -> None:
        client = MockClient()
        client._symbols_by_id[42] = SymbolInfo(name="EURUSD", symbol_id=42, digits=5)
        callback = MagicMock()

        client.on_symbol_details(callback)
        client.transport.on.assert_called_once()
        assert client.transport.on.call_args[0][0] == CMD_SYMBOL_DETAILS_PUSH
        handler = client.transport.on.call_args[0][1]

        body = _build_symbol_details_body(symbol_id=42)
        result = CommandResult(command=CMD_SYMBOL_DETAILS_PUSH, code=0, body=body)
        handler(result)

        callback.assert_called_once()
        details = callback.call_args[0][0]
        assert len(details) == 1
        assert details[0]["symbol_id"] == 42
        assert details[0]["symbol"] == "EURUSD"

    def test_unknown_symbol_id_no_symbol_key(self) -> None:
        client = MockClient()
        callback = MagicMock()

        client.on_symbol_details(callback)
        handler = client.transport.on.call_args[0][1]

        body = _build_symbol_details_body(symbol_id=999)
        result = CommandResult(command=CMD_SYMBOL_DETAILS_PUSH, code=0, body=body)
        handler(result)

        callback.assert_called_once()
        details = callback.call_args[0][0]
        assert len(details) == 1
        assert details[0]["symbol_id"] == 999
        assert "symbol" not in details[0]

    def test_empty_body_returns_empty_list(self) -> None:
        client = MockClient()
        callback = MagicMock()

        client.on_symbol_details(callback)
        handler = client.transport.on.call_args[0][1]

        result = CommandResult(command=CMD_SYMBOL_DETAILS_PUSH, code=0, body=b"")
        handler(result)

        callback.assert_called_once_with([])

    def test_stops_if_body_shrinks_during_decode(self) -> None:
        client = MockClient()
        client.transport.server_build = 6090
        callback = MagicMock()
        client.on_symbol_details(callback)
        handler = client.transport.on.call_args[0][1]
        body = _build_symbol_details_body(symbol_id=42) + _build_symbol_details_body(symbol_id=43)
        result = CommandResult(command=CMD_SYMBOL_DETAILS_PUSH, code=0, body=body)
        real_parse_at = SeriesCodec.parse_at

        def shrink_after_decode(body, schema, offset):
            values = real_parse_at(body, schema, offset)
            result.body = b""
            return values

        with patch("pymt5._push_handlers.SeriesCodec.parse_at", side_effect=shrink_after_decode):
            handler(result)

        details = callback.call_args.args[0]
        assert len(details) == 1
        assert details[0]["symbol_id"] == 42


# ---------------------------------------------------------------------------
# on_trade_result
# ---------------------------------------------------------------------------


class TestOnTradeResult:
    def test_callback_receives_parsed_trade_result(self) -> None:
        client = MockClient()
        callback = MagicMock()

        client.on_trade_result(callback)
        client.transport.on.assert_called_once()
        assert client.transport.on.call_args[0][0] == CMD_TRADE_RESULT_PUSH
        handler = client.transport.on.call_args[0][1]

        body = _build_trade_result_push_body()
        result = CommandResult(command=CMD_TRADE_RESULT_PUSH, code=0, body=body)
        handler(result)

        callback.assert_called_once()
        data = callback.call_args[0][0]
        assert isinstance(data, dict)
        assert "action_result_code" in data
        assert "result" in data
        assert "retcode" in data["result"]

    def test_action_only_body_no_result(self) -> None:
        """Body that only has the action part, no response part."""
        client = MockClient()
        callback = MagicMock()

        client.on_trade_result(callback)
        handler = client.transport.on.call_args[0][1]

        # Build only the action part
        action_fields = []
        for field in TRADE_RESULT_PUSH_SCHEMA:
            entry = dict(field)
            entry["propValue"] = 0
            if field["propType"] == PROP_F64:
                entry["propValue"] = 0.0
            action_fields.append(entry)
        body = SeriesCodec.serialize(action_fields)

        result = CommandResult(command=CMD_TRADE_RESULT_PUSH, code=0, body=body)
        handler(result)

        callback.assert_called_once()
        data = callback.call_args[0][0]
        assert "action_result_code" in data
        assert "result" not in data

    def test_empty_body_calls_callback_with_empty_dict(self) -> None:
        client = MockClient()
        callback = MagicMock()

        client.on_trade_result(callback)
        handler = client.transport.on.call_args[0][1]

        result = CommandResult(command=CMD_TRADE_RESULT_PUSH, code=0, body=b"")
        handler(result)

        callback.assert_called_once_with({})

    def test_build_6380_result_fields_parse(self) -> None:
        body = _build_trade_result_push_body_6380()
        # Observed build-6380 execution frames are 380 bytes on the wire.
        assert len(body) == 380

        data = _parse_trade_result_payload(body, server_build=6380)
        assert data["trade_symbol"] == "XAUUSD"
        # Legacy layout starts the comment 4 bytes late and eats "ca".
        assert data["comment"] == "cap123b"
        result = data["result"]
        assert result["retcode"] == 10009
        assert result["trade_order"] == 123456789
        assert result["volume"] == 1000000
        assert result["price"] == 3690.5
        assert result["bid"] == 3690.25
        assert result["ask"] == 3691.75

        # The same body under the legacy layout must not yield the retcode.
        legacy = _parse_trade_result_payload(body, server_build=0)
        assert legacy["result"]["retcode"] != 10009

    def test_on_trade_result_6380_uses_build_schema(self) -> None:
        client = MockClient()
        client.transport.server_build = 6380
        callback = MagicMock()

        client.on_trade_result(callback)
        handler = client.transport.on.call_args[0][1]

        body = _build_trade_result_push_body_6380()
        result = CommandResult(command=CMD_TRADE_RESULT_PUSH, code=0, body=body)
        handler(result)

        callback.assert_called_once()
        data = callback.call_args[0][0]
        assert data["comment"] == "cap123b"
        assert data["result"]["retcode"] == 10009

    def test_build_6380_golden_wire_layout(self) -> None:
        body = _build_trade_result_push_body_6380_golden()
        assert len(body) == 380

        data = _parse_trade_result_payload(body, server_build=6380)
        assert data["trade_symbol"] == "XAUUSD"
        assert data["trade_order"] == 111222333
        # Pins the unverified 4-byte price_bottom slot decode (see schemas.py).
        assert data["price_bottom"] == 1.5
        assert data["comment"] == "gold6380"
        result = data["result"]
        assert result["wire_field_0"] == 424242
        assert result["retcode"] == 10009
        assert result["wire_field_2"] == 777001
        assert result["trade_order"] == 444555666
        assert result["price"] == 3690.5
        assert result["bid"] == 3690.25
        assert result["ask"] == 3691.75
        assert result["comment"] == "done6380"

    def test_build_6380_truncated_bodies(self) -> None:
        body = _build_trade_result_push_body_6380_golden()
        assert _parse_trade_result_payload(b"", server_build=6380) == {}
        assert _parse_trade_result_payload(body[:239], server_build=6380) == {}
        action_only = _parse_trade_result_payload(body[:240], server_build=6380)
        assert action_only["comment"] == "gold6380"
        assert "result" not in action_only
        partial = _parse_trade_result_payload(body[:379], server_build=6380)
        assert partial["comment"] == "gold6380"
        assert "result" not in partial

    def test_on_trade_result_event_6380_uses_build_schema(self) -> None:
        client = MockClient()
        client.transport.server_build = 6380
        client._typed_trade_result_handlers = []
        events: list = []

        client.on_trade_result_event(events.append)
        handler = client.transport.on.call_args[0][1]

        body = _build_trade_result_push_body_6380()
        result = CommandResult(command=CMD_TRADE_RESULT_PUSH, code=0, body=body)
        handler(result)

        assert len(events) == 1
        event = events[0]
        assert isinstance(event, TradeResultEvent)
        assert event.retcode == 10009
        assert event.order == 123456789
        assert event.volume == 1000000
        assert event.price == 3690.5
        assert event.comment == "done123"


# ---------------------------------------------------------------------------
# on_trade_transaction
# ---------------------------------------------------------------------------


class TestOnTradeTransaction:
    def test_balance_update_type_2(self) -> None:
        client = MockClient()
        callback = MagicMock()

        client.on_trade_transaction(callback)
        client.transport.on.assert_called_once()
        assert client.transport.on.call_args[0][0] == CMD_TRADE_UPDATE_PUSH
        handler = client.transport.on.call_args[0][1]

        # type=2 is a balance update
        update_type = struct.pack("<I", 2)
        # Build a balance info section
        from pymt5.schemas import TRADE_UPDATE_BALANCE_SCHEMA

        balance_fields = []
        for field in TRADE_UPDATE_BALANCE_SCHEMA:
            entry = dict(field)
            entry["propValue"] = 100.0  # some dummy balance value
            balance_fields.append(entry)
        balance_data = SeriesCodec.serialize(balance_fields)
        # Add empty deals and positions (count=0 each)
        empty_counted = struct.pack("<I", 0)
        body = update_type + balance_data + empty_counted + empty_counted

        result = CommandResult(command=CMD_TRADE_UPDATE_PUSH, code=0, body=body)
        handler(result)

        callback.assert_called_once()
        data = callback.call_args[0][0]
        assert data["update_type"] == 2
        assert "balance_info" in data
        assert data["balance_info"]["balance"] == 100.0

    def test_order_transaction_type_not_2(self) -> None:
        client = MockClient()
        callback = MagicMock()

        client.on_trade_transaction(callback)
        handler = client.transport.on.call_args[0][1]

        # type=0 is an order transaction (not balance update)
        update_type = struct.pack("<I", 0)
        # Build a transaction section
        from pymt5.schemas import TRADE_TRANSACTION_SCHEMA

        txn_fields = []
        for field in TRADE_TRANSACTION_SCHEMA:
            entry = dict(field)
            entry["propValue"] = 1
            txn_fields.append(entry)
        txn_data = SeriesCodec.serialize(txn_fields)
        body = update_type + txn_data

        result = CommandResult(command=CMD_TRADE_UPDATE_PUSH, code=0, body=body)
        handler(result)

        callback.assert_called_once()
        data = callback.call_args[0][0]
        assert data["update_type"] == 0
        assert data["flag_mask"] == 1
        assert data["transaction_id"] == 1
        assert data["transaction_type"] == 1

    def test_body_too_short_no_callback(self) -> None:
        client = MockClient()
        callback = MagicMock()

        client.on_trade_transaction(callback)
        handler = client.transport.on.call_args[0][1]

        # Body shorter than 4 bytes => handler returns early
        result = CommandResult(command=CMD_TRADE_UPDATE_PUSH, code=0, body=b"\x01")
        handler(result)

        callback.assert_not_called()


# ---------------------------------------------------------------------------
# _cache_tick_push
# ---------------------------------------------------------------------------


class TestCacheTickPush:
    def test_caches_tick_by_id(self) -> None:
        client = MockClient()
        client._symbols_by_id[1] = SymbolInfo(name="EURUSD", symbol_id=1, digits=5)

        body = _build_tick_body(symbol_id=1, bid=1.12345, ask=1.12350)
        result = CommandResult(command=CMD_TICK_PUSH, code=0, body=body)
        client._cache_tick_push(result)

        assert 1 in client._tick_cache_by_id
        assert abs(client._tick_cache_by_id[1]["bid"] - 1.12345) < 1e-9

    def test_caches_tick_by_name(self) -> None:
        client = MockClient()
        client._symbols_by_id[1] = SymbolInfo(name="EURUSD", symbol_id=1, digits=5)

        body = _build_tick_body(symbol_id=1, bid=1.12345)
        result = CommandResult(command=CMD_TICK_PUSH, code=0, body=body)
        client._cache_tick_push(result)

        assert "EURUSD" in client._tick_cache_by_name
        assert abs(client._tick_cache_by_name["EURUSD"]["bid"] - 1.12345) < 1e-9

    def test_tick_history_appended(self) -> None:
        client = MockClient()
        client._symbols_by_id[1] = SymbolInfo(name="EURUSD", symbol_id=1, digits=5)

        for i in range(3):
            body = _build_tick_body(symbol_id=1, bid=1.0 + i * 0.001)
            result = CommandResult(command=CMD_TICK_PUSH, code=0, body=body)
            client._cache_tick_push(result)

        assert 1 in client._tick_history_by_id
        assert len(client._tick_history_by_id[1]) == 3
        assert "EURUSD" in client._tick_history_by_name
        assert len(client._tick_history_by_name["EURUSD"]) == 3

    def test_tick_history_respects_limit(self) -> None:
        client = MockClient()
        client._tick_history_limit = 5
        client._symbols_by_id[1] = SymbolInfo(name="EURUSD", symbol_id=1, digits=5)

        for i in range(10):
            body = _build_tick_body(symbol_id=1, bid=1.0 + i * 0.001)
            result = CommandResult(command=CMD_TICK_PUSH, code=0, body=body)
            client._cache_tick_push(result)

        assert len(client._tick_history_by_id[1]) == 5

    def test_tick_history_name_and_id_share_same_deque(self) -> None:
        client = MockClient()
        client._symbols_by_id[1] = SymbolInfo(name="EURUSD", symbol_id=1, digits=5)

        body = _build_tick_body(symbol_id=1, bid=1.10)
        result = CommandResult(command=CMD_TICK_PUSH, code=0, body=body)
        client._cache_tick_push(result)

        # Both should reference the same deque object
        assert client._tick_history_by_id[1] is client._tick_history_by_name["EURUSD"]

    def test_empty_body_no_error(self) -> None:
        client = MockClient()
        result = CommandResult(command=CMD_TICK_PUSH, code=0, body=b"")
        client._cache_tick_push(result)

        assert len(client._tick_cache_by_id) == 0
        assert len(client._tick_cache_by_name) == 0

    def test_unknown_symbol_id_cached_by_id_only(self) -> None:
        client = MockClient()

        body = _build_tick_body(symbol_id=999, bid=2.0)
        result = CommandResult(command=CMD_TICK_PUSH, code=0, body=body)
        client._cache_tick_push(result)

        assert 999 in client._tick_cache_by_id
        assert len(client._tick_cache_by_name) == 0

    def test_multiple_symbols_cached_separately(self) -> None:
        client = MockClient()
        client._symbols_by_id[1] = SymbolInfo(name="EURUSD", symbol_id=1, digits=5)
        client._symbols_by_id[2] = SymbolInfo(name="GBPUSD", symbol_id=2, digits=5)

        body = _build_tick_body(symbol_id=1, bid=1.1) + _build_tick_body(symbol_id=2, bid=1.3)
        result = CommandResult(command=CMD_TICK_PUSH, code=0, body=body)
        client._cache_tick_push(result)

        assert 1 in client._tick_cache_by_id
        assert 2 in client._tick_cache_by_id
        assert "EURUSD" in client._tick_cache_by_name
        assert "GBPUSD" in client._tick_cache_by_name

    def test_eviction_stops_when_access_order_is_inconsistent(self) -> None:
        client = MockClient()
        client._max_tick_symbols = 1
        client._tick_history_by_id = {1: ["first"], 2: ["second"]}
        client._tick_history_access_order = []
        client._parse_ticks = MagicMock(return_value=[{"symbol_id": 3}])

        client._cache_tick_push(CommandResult(command=CMD_TICK_PUSH, code=0, body=b""))

        assert set(client._tick_history_by_id) == {1, 2}
        assert client._tick_history_by_id[1] == ["first"]
        assert client._tick_history_by_id[2] == ["second"]
        assert client._tick_history_access_order == []


# ---------------------------------------------------------------------------
# _cache_book_push
# ---------------------------------------------------------------------------


class TestCacheBookPush:
    def test_caches_book_by_id(self) -> None:
        client = MockClient()
        client._symbols_by_id[42] = SymbolInfo(name="EURUSD", symbol_id=42, digits=5)

        body = _build_book_body(symbol_id=42)
        result = CommandResult(command=CMD_BOOK_PUSH, code=0, body=body)
        client._cache_book_push(result)

        assert 42 in client._book_cache_by_id
        assert client._book_cache_by_id[42]["symbol_id"] == 42
        assert len(client._book_cache_by_id[42]["bids"]) == 1
        assert len(client._book_cache_by_id[42]["asks"]) == 1

    def test_caches_book_by_name(self) -> None:
        client = MockClient()
        client._symbols_by_id[42] = SymbolInfo(name="EURUSD", symbol_id=42, digits=5)

        body = _build_book_body(symbol_id=42)
        result = CommandResult(command=CMD_BOOK_PUSH, code=0, body=body)
        client._cache_book_push(result)

        assert "EURUSD" in client._book_cache_by_name
        assert client._book_cache_by_name["EURUSD"]["symbol"] == "EURUSD"

    def test_empty_body_no_error(self) -> None:
        client = MockClient()
        result = CommandResult(command=CMD_BOOK_PUSH, code=0, body=b"")
        client._cache_book_push(result)

        assert len(client._book_cache_by_id) == 0
        assert len(client._book_cache_by_name) == 0

    def test_unknown_symbol_id_cached_by_id_only(self) -> None:
        client = MockClient()

        body = _build_book_body(symbol_id=999)
        result = CommandResult(command=CMD_BOOK_PUSH, code=0, body=body)
        client._cache_book_push(result)

        assert 999 in client._book_cache_by_id
        assert len(client._book_cache_by_name) == 0

    def test_cache_overwrites_previous_entry(self) -> None:
        client = MockClient()
        client._symbols_by_id[42] = SymbolInfo(name="EURUSD", symbol_id=42, digits=5)

        body1 = _build_book_body(symbol_id=42, bid_price=1.10, ask_price=1.11)
        result1 = CommandResult(command=CMD_BOOK_PUSH, code=0, body=body1)
        client._cache_book_push(result1)

        body2 = _build_book_body(symbol_id=42, bid_price=1.20, ask_price=1.21)
        result2 = CommandResult(command=CMD_BOOK_PUSH, code=0, body=body2)
        client._cache_book_push(result2)

        assert abs(client._book_cache_by_id[42]["bids"][0]["price"] - 1.20) < 1e-9
        assert abs(client._book_cache_by_id[42]["asks"][0]["price"] - 1.21) < 1e-9

    def test_short_body_no_crash(self) -> None:
        client = MockClient()
        # 3 bytes -- less than 4, so _parse_book_entries returns []
        result = CommandResult(command=CMD_BOOK_PUSH, code=0, body=b"\x01\x02\x03")
        client._cache_book_push(result)

        assert len(client._book_cache_by_id) == 0


# ---------------------------------------------------------------------------
# Handler return values
# ---------------------------------------------------------------------------


class TestHandlerReturnValues:
    """Verify that all on_* methods return the handler/callback for use with transport.off()."""

    def test_on_tick_returns_handler(self) -> None:
        client = MockClient()
        handler = client.on_tick(MagicMock())
        assert callable(handler)

    def test_on_position_update_returns_handler(self) -> None:
        client = MockClient()
        handler = client.on_position_update(MagicMock())
        assert callable(handler)

    def test_on_order_update_returns_handler(self) -> None:
        client = MockClient()
        handler = client.on_order_update(MagicMock())
        assert callable(handler)

    def test_on_trade_update_returns_handler(self) -> None:
        client = MockClient()
        handler = client.on_trade_update(MagicMock())
        assert callable(handler)

    def test_on_symbol_update_returns_callback(self) -> None:
        client = MockClient()
        cb = MagicMock()
        assert client.on_symbol_update(cb) is cb

    def test_on_account_update_returns_handler(self) -> None:
        client = MockClient()
        handler = client.on_account_update(MagicMock())
        assert callable(handler)

    def test_on_login_status_returns_callback(self) -> None:
        client = MockClient()
        cb = MagicMock()
        assert client.on_login_status(cb) is cb

    def test_on_book_update_returns_handler(self) -> None:
        client = MockClient()
        handler = client.on_book_update(MagicMock())
        assert callable(handler)

    def test_on_symbol_details_returns_handler(self) -> None:
        client = MockClient()
        handler = client.on_symbol_details(MagicMock())
        assert callable(handler)

    def test_on_trade_result_returns_handler(self) -> None:
        client = MockClient()
        handler = client.on_trade_result(MagicMock())
        assert callable(handler)

    def test_on_trade_transaction_returns_handler(self) -> None:
        client = MockClient()
        handler = client.on_trade_transaction(MagicMock())
        assert callable(handler)
