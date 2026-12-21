"""Message encoding and decoding, and the layout hash."""
import struct

from custom_components.pinetime.aioinfinitime import protocol as p


def _layout(name="Home"):
    tile = p.TileLayout(p.Domain.LIGHT, p.Features.BRIGHTNESS, "Lamp")
    return p.Layout((p.PageLayout(name, (tile,)), p.PageLayout("Two", ())))


def test_fit_text_cuts_at_a_character():
    assert p.fit_text("Wohnzimmerlampe!", 15) == b"Wohnzimmerlampe"
    # "é" is 2 bytes: never cut in half
    assert p.fit_text("aaaaaaaaaaaaaaé", 15) == b"aaaaaaaaaaaaaa"


def test_layout_id_follows_the_content():
    assert _layout().layout_id == _layout().layout_id
    assert _layout().layout_id != _layout("Kitchen").layout_id
    assert _layout().layout_id != 0


def test_layout_messages_in_order_and_fit():
    layout = _layout()
    messages = layout.messages()
    codes = [m[0] for m in messages]
    assert codes == [p.HostCode.LAYOUT_START, p.HostCode.PAGE, p.HostCode.TILE,
                     p.HostCode.PAGE, p.HostCode.LAYOUT_END]
    assert len(messages[0]) == 6
    assert struct.unpack_from("<IB", messages[0], 1) == (layout.layout_id, 2)
    assert struct.unpack_from("<I", messages[-1], 1) == (layout.layout_id,)
    assert all(len(m) <= 20 for m in messages)


def test_long_name_and_area_go_in_extra_messages():
    tile = p.TileLayout(p.Domain.LIGHT, p.Features.NONE, "Ceiling Fan Speed Control", area="Living room")
    tile_msg, more, area = p.encode_tile(0, 3, tile)
    assert tile_msg[:5] == bytes([p.HostCode.TILE, 0, 3, p.Domain.LIGHT, 0])
    assert tile_msg[5:] + more[3:] == b"Ceiling Fan Speed Contro"  # cut at 24 bytes
    assert more[:3] == bytes([p.HostCode.TILE_NAME_MORE, 0, 3])
    assert area == bytes([p.HostCode.TILE_AREA, 0, 3]) + b"Living room"
    assert all(len(m) <= 20 for m in (tile_msg, more, area))
    short = p.encode_tile(1, 0, p.TileLayout(p.Domain.SWITCH, p.Features.NONE, "Fan"))
    assert short == [bytes([p.HostCode.TILE, 1, 0, p.Domain.SWITCH, 0]) + b"Fan"]
    with_area = p.Layout((p.PageLayout("Lights", (tile,)),))
    assert with_area.layout_id != p.Layout((p.PageLayout("Lights", (p.TileLayout(
        p.Domain.LIGHT, p.Features.NONE, "Ceiling Fan Speed Control"),)),)).layout_id


def test_no_pages_is_a_layout_of_its_own():
    empty = p.Layout(())
    assert empty.layout_id != 0
    assert [m[0] for m in empty.messages()] == [p.HostCode.LAYOUT_START, p.HostCode.LAYOUT_END]


def test_encode_state():
    state = p.TileState(p.State.ON, 40, 2700, p.VALUE_NONE)
    data = p.encode_state(1, 2, state)
    assert data == struct.pack("<BBBBBhh", p.HostCode.STATE, 1, 2, 2, 40, 2700, 0x7FFF)
    assert p.encode_state(0, 0, p.TileState(p.State.ON, 300))[4] == p.LEVEL_NONE


def test_encode_command_result():
    assert p.encode_command_result(7, p.Result.UNAVAILABLE) == bytes([0x11, 7, 2])


def test_decode_watch_messages():
    hello = p.decode_watch(struct.pack("<BBIB", 0x81, 1, 0xDEADBEEF, 1))
    assert hello == p.Hello(1, 0xDEADBEEF, True)
    assert p.decode_watch(struct.pack("<BIB", 0x82, 5, 1)) == p.LayoutDone(5, False)
    assert p.decode_watch(struct.pack("<BBBBBh", 0x83, 9, 1, 3, 11, -50)) == p.Command(9, 1, 3, 11, -50)
    assert p.decode_watch(bytes([0x84, 1, 2])) == p.AppState(True, 2)
    assert p.decode_watch(bytes([0x81, 1])) is None
    assert p.decode_watch(b"") is None


def test_decode_info():
    info = p.decode_info(struct.pack("<BBBBI", 1, 8, 4, 15, 42))
    assert info == p.Info(1, 8, 4, 15, 42)
    assert p.decode_info(b"\x01") is None


def test_decode_advert():
    assert p.decode_advert({0xFFFF: bytes([0x48, 0x11])}) == 0x11
    assert p.advert_version(0x11) == 1
    assert p.advert_status_sequence(0x1E) == 3
    assert p.advert_status_sequence(0x12) == 0
    assert p.decode_advert({0xFFFF: bytes([0x47, 0x11])}) is None
    assert p.decode_advert({}) is None


def test_heart_rate():
    assert p.decode_heart_rate(bytes([0, 72])) == 72
    assert p.decode_heart_rate(bytes([1, 0x2C, 0x01])) == 300
    assert p.decode_heart_rate(bytes([0, 0])) is None


def test_info_with_and_without_the_newer_bytes():
    old = p.decode_info(bytes([1, 8, 4, 15]) + (7).to_bytes(4, "little"))
    assert (old.features, old.mtu) == (0, None)
    new = p.decode_info(bytes([1, 8, 4, 15]) + (7).to_bytes(4, "little") + bytes([1]) + (256).to_bytes(2, "little"))
    assert (new.features, new.mtu) == (p.FEATURE_LARGE_DFU_PACKETS, 256)
