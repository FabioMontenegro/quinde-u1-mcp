from quinde_u1_mcp import paint


def test_roundtrip_and_remap():
    for s in ["4", "8", "0C", "1C", "0C0C0C0C4A0C3", "0C0C440C40C10CA20C3", "0C0C0C420C44A40C0C63"]:
        assert paint.encode(paint.decode(s)) == s
    assert paint.remap_string("8", {2: 1}) == "4"
    assert paint.remap_string("1C", {4: 1}) == "4"
    assert paint.remap_string("4", {1: 4}) == "1C"
    t = paint.decode("0C0C0C0C4A0C3")
    counts = paint.count_states(t)
    swapped = paint.count_states(paint.decode(paint.remap_string("0C0C0C0C4A0C3", {3: 2, 1: 3})))
    assert sum(counts.values()) == sum(swapped.values())
