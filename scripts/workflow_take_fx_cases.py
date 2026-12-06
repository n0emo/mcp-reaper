"""Take FX checks against native reads in the disposable workflow project."""

import hashlib
import math


def exercise_take_fx(mcp, _reaper, _scratch, _track_guid, take_guid):
    take = {"take_guid": take_guid}
    original = mcp.tool("get_take", take)
    revision = original["revision"]

    def edit(tool, **args):
        nonlocal revision
        result = mcp.tool(tool, {**args, "expected_revision": revision})
        revision = result["revision"]
        return result

    def read(tool, **args):
        result = mcp.tool(tool, args)
        assert result["revision"] == revision, result
        return result

    item = original["take"]["item_guid"]
    media_path = original["take"]["source"]["path"]
    alternate = edit("add_audio_take", item_guid=item, path=media_path, name="FX isolation", make_active=False)["take"]
    other = {"take_guid": alternate["take_guid"]}
    assert read("get_item", item_guid=item)["item"]["active_take_guid"] == take_guid
    assert read("list_take_fx", **take)["total"] == read("list_take_fx", **other)["total"] == 0

    installed = mcp.tool("list_installed_fx", {"query": "ReaEQ"})["effects"]
    assert installed, "The bundled ReaEQ effect is required"
    effect = next((fx for fx in installed if fx["name"] == "VST: ReaEQ (Cockos)"), installed[0])
    fx = edit("add_take_fx", **take, ident=effect["ident"])["fx"]
    target = {**take, "fx_guid": fx["fx_guid"]}
    assert fx["index"] == 0 and fx["enabled"] and not fx["offline"], fx
    assert read("list_take_fx", **take, limit=1)["effects"] == [fx]
    params = read("list_take_fx_parameters", **target, limit=2)
    assert len(params["parameters"]) == 2 and params["total"] > 2 and params["next_offset"] == 2, params
    param = params["parameters"][0]
    selector = {"ident": param["ident"]} if param.get("ident") else {"index": param["index"]}
    updated = edit("set_take_fx_parameter", **target, **selector, normalized=0.25)["parameter"]
    assert math.isclose(updated["normalized"], 0.25, abs_tol=0.001), updated
    assert "ReaEQ" in read("get_take_fx_config", **target, key="fx_name")["value"]
    edit("set_take_fx_config", **target, key="renamed_name", value="Take EQ Δ")
    assert read("list_take_fx", **take)["effects"][0]["name"] == "Take EQ Δ"
    existing_pin = read("get_take_fx_pin", **target, direction="input", pin=0)
    expected_low = 2 if existing_pin["low"] != 2 else 1
    edit("set_take_fx_pin", **target, direction="input", pin=0, low=expected_low, high=0)
    assert read("get_take_fx_pin", **target, direction="input", pin=0)["low"] == expected_low
    edit("set_take_fx_pin", **target, direction="input", pin=0, low=existing_pin["low"], high=existing_pin["high"])
    disabled = edit("set_take_fx", **target, enabled=False)["fx"]
    assert not disabled["enabled"], disabled
    offline = edit("set_take_fx", **target, offline=True)["fx"]
    assert offline["offline"], offline
    enabled = edit("set_take_fx", **target, offline=False, enabled=True)["fx"]
    assert enabled["enabled"] and not enabled["offline"], enabled

    cloned = edit("transfer_take_fx", **target, destination_take_guid=other["take_guid"], move=False)["fx"]
    assert cloned["fx_guid"] != target["fx_guid"], cloned
    provided = mcp.tool("list_installed_fx", {"query": "Container"})["effects"]
    container_ident = next(fx["ident"] for fx in provided if fx["name"] == "Container")
    container = edit("add_take_fx", **take, ident=container_ident)["fx"]
    assert container["is_container"] and container["child_count"] == 0, container
    nested = edit("transfer_take_fx", **target, destination_take_guid=take_guid,
                  parent_fx_guid=container["fx_guid"], move=True)["fx"]
    assert nested["fx_guid"] == target["fx_guid"] and nested["parent_fx_guid"] == container["fx_guid"], nested
    child = read("list_take_fx", **take, parent_fx_guid=container["fx_guid"])
    assert child["total"] == 1 and child["effects"][0]["fx_guid"] == target["fx_guid"], child

    before = revision
    native = mcp.tool("execute_lua", {"args": [take_guid, other["take_guid"]], "source": """
        local results = {}
        for item_index = 0, reaper.CountMediaItems(0) - 1 do
            local item = reaper.GetMediaItem(0, item_index)
            for i = 0, reaper.CountTakes(item) - 1 do
                local take = reaper.GetTake(item, i)
                local ok, guid = reaper.GetSetMediaItemTakeInfo_String(take, 'GUID', '', false)
                if ok and (guid == args[1] or guid == args[2]) then
                    local has_child, address = reaper.TakeFX_GetNamedConfigParm(take, 0, 'container_item.0')
                    local chosen = has_child and assert(tonumber(address)) or 0
                    results[guid] = {count = reaper.TakeFX_GetCount(take),
                        guid = reaper.TakeFX_GetFXGUID(take, chosen), enabled = reaper.TakeFX_GetEnabled(take, chosen)}
                end
            end
        end
        return results
    """})
    assert native["status"] == "ok", native
    state = native["values"][0]
    assert state[take_guid] == {"count": 1, "guid": target["fx_guid"], "enabled": True}, state
    assert state[other["take_guid"]]["guid"] == cloned["fx_guid"], state
    revision = native["revision"]
    assert revision != before

    original_chain = read("get_take_fx_chain", **take)
    isolated_chain = read("get_take_fx_chain", **other)
    assert original_chain["bytes"] == len(bytes.fromhex(original_chain["data_hex"])) > 0
    assert b"<TAKEFX" in bytes.fromhex(original_chain["data_hex"])
    for invalid in [isolated_chain["data_hex"], b"<TAKEFX\n>\nPOSITION 99\n".hex()]:
        mcp.tool("replace_take_fx_chain", {**take, "data_hex": invalid, "expected_revision": revision}, error=True)
        assert read("get_take_fx_chain", **take)["data_hex"] == original_chain["data_hex"]
    edit("replace_take_fx_chain", **take, data_hex="")
    assert read("list_take_fx", **take)["total"] == 0
    assert read("get_take_fx_chain", **other)["data_hex"] == isolated_chain["data_hex"]
    edit("replace_take_fx_chain", **take, data_hex=original_chain["data_hex"])
    restored = read("list_take_fx", **take, parent_fx_guid=container["fx_guid"])
    assert restored["effects"][0]["fx_guid"] == target["fx_guid"], restored
    assert read("get_take_fx_chain", **other)["data_hex"] == isolated_chain["data_hex"]
    assert read("get_item", item_guid=item)["item"]["active_take_guid"] == take_guid

    edit("show_take_fx_window", **target, mode="show_float")
    hidden = edit("show_take_fx_window", **target, mode="hide_float")
    assert not hidden["floating"], hidden
    edit("delete_take_fx", **take, fx_guid=container["fx_guid"])
    edit("delete_take_fx", **other, fx_guid=cloned["fx_guid"])
    assert read("list_take_fx", **take)["total"] == read("list_take_fx", **other)["total"] == 0
    return {
        "take_guid": take_guid, "container_guid": container["fx_guid"],
        "original_chain_sha256": hashlib.sha256(bytes.fromhex(original_chain["data_hex"])).hexdigest(),
        "native_counts": {guid: row["count"] for guid, row in state.items()},
        "isolated_take_guid": other["take_guid"],
        "remaining_fx": 0,
    }
