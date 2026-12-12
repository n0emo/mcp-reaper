use std::collections::BTreeSet;
use std::fs;
use std::path::Path;

use jsonschema::Registry;
use serde_json::{Value, json};

fn records(source: &str) -> Vec<Value> {
    serde_json::from_str(source).unwrap()
}

#[test]
fn transport_decisions_are_valid_deferred_records() {
    const ROOT_URI: &str = "https://mcp-reaper.local/";
    let mut resources = Registry::new();
    for path in [
        "schemas/planned/evidence/profile.schema.json",
        "schemas/planned/distribution/transport-decision.schema.json",
    ] {
        let schema: Value = serde_json::from_str(
            &fs::read_to_string(Path::new(env!("MCP_REAPER_ROOT")).join(path)).unwrap(),
        )
        .unwrap();
        resources = resources.add(format!("{ROOT_URI}{path}"), schema).unwrap();
    }
    let registry = resources.prepare().unwrap();
    let schema: Value = serde_json::from_str(
        &fs::read_to_string(
            Path::new(env!("MCP_REAPER_ROOT"))
                .join("schemas/planned/distribution/transport-decision.schema.json"),
        )
        .unwrap(),
    )
    .unwrap();
    let validator = jsonschema::draft202012::options()
        .offline()
        .with_base_uri(format!(
            "{ROOT_URI}schemas/planned/distribution/transport-decision.schema.json"
        ))
        .with_registry(&registry)
        .build(&schema)
        .unwrap();

    let document =
        fs::read_to_string(Path::new(env!("MCP_REAPER_ROOT")).join("docs/transport-decisions.md"))
            .unwrap();
    let mut topics = BTreeSet::new();
    for block in document.split("```json").skip(1) {
        let body = block.split("\n```").next().unwrap();
        let decision: Value = serde_json::from_str(body).unwrap();
        validator
            .validate(&decision)
            .unwrap_or_else(|error| panic!("invalid transport decision: {error}"));
        assert_eq!(decision["decision"], "deferred");
        topics.insert(decision["topic"].as_str().unwrap().to_owned());
    }
    assert_eq!(
        topics,
        BTreeSet::from(["official_rust_sdk".to_owned(), "streamable_http".to_owned()])
    );
}

#[test]
fn published_inventory_artifacts_match_the_catalog_contracts() {
    let tools = records(include_str!("../../../schemas/discovery-tools.json"));
    let output =
        |name: &str| &tools.iter().find(|tool| tool["name"] == name).unwrap()["outputSchema"];
    let artifact: Value =
        serde_json::from_str(include_str!("../../../schemas/api-inventory-artifact.json")).unwrap();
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
        serde_json::from_str(include_str!("../../../schemas/module-manifest.json")).unwrap();
    let validate = jsonschema::draft202012::new(&schema).unwrap();
    let mut declaration: Value = serde_json::from_str(include_str!(
        "../../../tests/fixtures/discovery-module.json"
    ))
    .unwrap();
    assert!(validate.is_valid(&declaration));
    declaration["apis"][0]["contexts"] = json!(["project", "project"]);
    assert!(!validate.is_valid(&declaration));
    declaration["apis"][0]["contexts"] = json!(["project"]);
    declaration["module"]["id"] = json!("reaper");
    assert!(!validate.is_valid(&declaration));
}

#[test]
fn domain_quantities_distinguish_units_and_coordinate_sources() {
    let tracks = records(include_str!("../../../schemas/track-tools.json"));
    let properties = &tracks
        .iter()
        .find(|tool| tool["name"] == "set_track")
        .unwrap()["inputSchema"]["properties"]["properties"]["properties"];
    assert_eq!(properties["volume"]["x-unit"], "linear_gain");
    assert_eq!(properties["play_offset"]["x-unit"], "dependent");

    let midi = records(include_str!("../../../schemas/midi-tools.json"));
    let positions = &midi
        .iter()
        .find(|tool| tool["name"] == "convert_midi_positions")
        .unwrap()["outputSchema"]["properties"]["positions"]["items"]["properties"];
    assert_eq!(positions["ppq"]["x-unit"], "midi_ticks");
    assert_eq!(positions["item_qn"]["x-unit"], "quarter_notes");
    assert_eq!(positions["project_seconds"]["x-unit"], "seconds");

    let project = records(include_str!("../../../schemas/v013-tools.json"));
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

#[test]
fn render_settings_report_full_bounded_target_lists() {
    let workflow = records(include_str!("../../../schemas/workflow-tools.json"));
    let targets: Vec<Value> = (0..107)
        .map(|index| json!(format!("/output/render multi Δ's/region-{index:03}.wav")))
        .collect();
    let settings = json!({
        "settings_mask": 0,
        "bounds_flag": 3,
        "channels": 2,
        "sample_rate": 48000,
        "start_seconds": 0,
        "end_seconds": 1,
        "tail_flags": 0,
        "tail_ms": 0,
        "dither_flags": 0,
        "normalize_flags": 0,
        "normalize_target": 1,
        "brickwall_limit": 1,
        "directory": "/output/render multi Δ's",
        "pattern": "$region",
        "format": "evaw",
        "secondary_format": ""
    });
    for name in ["get_render_settings", "set_render_settings"] {
        let schema = &workflow.iter().find(|tool| tool["name"] == name).unwrap()["outputSchema"];
        assert_eq!(schema["properties"]["targets"]["maxItems"], 1024);
        assert_eq!(schema["properties"]["target_count"]["x-unit"], "count");
        let required: BTreeSet<&str> = schema["required"]
            .as_array()
            .unwrap()
            .iter()
            .map(|value| value.as_str().unwrap())
            .collect();
        assert_eq!(
            required,
            BTreeSet::from(["revision", "settings", "targets"])
        );
        let validate = jsonschema::draft202012::new(schema).unwrap();
        assert!(validate.is_valid(&json!({
            "settings": settings,
            "targets": targets,
            "revision": "pre-preview-bridge-revision"
        })));
        assert!(validate.is_valid(&json!({
            "settings": settings,
            "targets": targets,
            "target_count": 107,
            "targets_truncated": false,
            "revision": "fixture-revision"
        })));
    }
}
