use serde_json::{Value, json};

fn records(source: &str) -> Vec<Value> {
    serde_json::from_str(source).unwrap()
}

#[test]
fn published_inventory_artifacts_match_the_catalog_contracts() {
    let tools = records(include_str!("../schemas/discovery-tools.json"));
    let output =
        |name: &str| &tools.iter().find(|tool| tool["name"] == name).unwrap()["outputSchema"];
    let artifact: Value =
        serde_json::from_str(include_str!("../schemas/api-inventory-artifact.json")).unwrap();
    jsonschema::draft202012::new(&artifact).unwrap();
    let definitions = &artifact["$defs"];
    for (name, tool) in [
        ("api", "search_apis"),
        ("action", "search_actions"),
        ("extension", "search_extensions"),
    ] {
        assert_eq!(
            definitions[name],
            output(tool)["properties"]["entries"]["items"],
            "Published snapshot {name} differs from its MCP row"
        );
    }
    assert_eq!(
        definitions["qualification"],
        *output("get_api_qualification_profile")
    );

    let mut inventory =
        output("list_api_inventory_history")["properties"]["entries"]["items"].clone();
    inventory["properties"]
        .as_object_mut()
        .unwrap()
        .remove("artifact_path");
    inventory["required"]
        .as_array_mut()
        .unwrap()
        .retain(|field| field != "artifact_path");
    assert_eq!(definitions["inventory"], inventory);
}

#[test]
fn module_manifest_bounds_and_identity_are_declared() {
    let schema: Value =
        serde_json::from_str(include_str!("../schemas/module-manifest.json")).unwrap();
    let validate = jsonschema::draft202012::new(&schema).unwrap();
    let mut declaration: Value =
        serde_json::from_str(include_str!("fixtures/discovery-module.json")).unwrap();
    assert!(validate.is_valid(&declaration));
    declaration["apis"][0]["contexts"] = json!(["project", "project"]);
    assert!(!validate.is_valid(&declaration));
    declaration["apis"][0]["contexts"] = json!(["project"]);
    declaration["module"]["id"] = json!("reaper");
    assert!(!validate.is_valid(&declaration));
}

#[test]
fn domain_quantities_distinguish_units_and_coordinate_sources() {
    let tracks = records(include_str!("../schemas/track-tools.json"));
    let properties = &tracks
        .iter()
        .find(|tool| tool["name"] == "set_track")
        .unwrap()["inputSchema"]["properties"]["properties"]["properties"];
    assert_eq!(properties["volume"]["x-unit"], "linear_gain");
    assert_eq!(properties["play_offset"]["x-unit"], "dependent");

    let midi = records(include_str!("../schemas/midi-tools.json"));
    let positions = &midi
        .iter()
        .find(|tool| tool["name"] == "convert_midi_positions")
        .unwrap()["outputSchema"]["properties"]["positions"]["items"]["properties"];
    assert_eq!(positions["ppq"]["x-unit"], "midi_ticks");
    assert_eq!(positions["item_qn"]["x-unit"], "quarter_notes");
    assert_eq!(positions["project_seconds"]["x-unit"], "seconds");

    let project = records(include_str!("../schemas/v013-tools.json"));
    let conversion = &project
        .iter()
        .find(|tool| tool["name"] == "convert_project_time")
        .unwrap();
    let validate = jsonschema::draft202012::new(&conversion["inputSchema"]).unwrap();
    assert!(validate.is_valid(&json!({"unit":"samples","position":1.5})));
    assert_eq!(
        conversion["outputSchema"]["properties"]["samples"]["x-unit"],
        "sample_frames"
    );
}
