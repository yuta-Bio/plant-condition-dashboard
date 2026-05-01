from ble_receiver.parser import parse_moisture_raw


def test_parse_valid_value() -> None:
    assert parse_moisture_raw((42).to_bytes(2, "little", signed=False)) == 42


def test_parse_uint16_max() -> None:
    assert parse_moisture_raw((65535).to_bytes(2, "little", signed=False)) == 65535


def test_parse_invalid_length() -> None:
    try:
        parse_moisture_raw(b"\x01")
    except ValueError:
        return
    assert False, "Expected ValueError"
