use jsonschema::{Registry, Validator};
use serde_json::{Value, json};
use std::collections::{BTreeMap, BTreeSet};
use std::fs;
use std::path::Path;

const ROOT_URI: &str = "https://mcp-reaper.local/";
const DRAFT: &str = "https://json-schema.org/draft/2020-12/schema";

fn documents(directory: &Path) -> BTreeMap<String, Value> {
    let mut files = BTreeMap::new();
    for entry in fs::read_dir(Path::new(env!("MCP_REAPER_ROOT")).join(directory)).unwrap() {
        let path = directory.join(entry.unwrap().file_name());
        if Path::new(env!("MCP_REAPER_ROOT")).join(&path).is_dir() {
            files.extend(documents(&path));
        } else if path
            .extension()
            .is_some_and(|extension| extension == "json")
        {
            let content =
                fs::read_to_string(Path::new(env!("MCP_REAPER_ROOT")).join(&path)).unwrap();
            let value = serde_json::from_str(&content)
                .unwrap_or_else(|error| panic!("{}: {error}", path.display()));
            files.insert(path.to_str().unwrap().replace('\\', "/"), value);
        }
    }
    files
}

fn compile(path: &str, schema: &Value, registry: &Registry) -> Validator {
    jsonschema::draft202012::meta::validate(schema)
        .unwrap_or_else(|error| panic!("{path}: {error}"));
    jsonschema::draft202012::options()
        .offline()
        .should_validate_formats(true)
        .with_base_uri(format!("{ROOT_URI}{path}"))
        .with_registry(registry)
        .build(schema)
        .unwrap_or_else(|error| panic!("{path}: {error}"))
}

#[test]
fn planned_contracts_compile_offline_and_match_positive_and_negative_examples() {
    let schemas = documents(Path::new("schemas/planned"));
    let mut resources = Registry::new();
    for (path, schema) in &schemas {
        if path.ends_with(".schema.json") {
            let uri = format!("{ROOT_URI}{path}");
            assert_eq!(schema["$id"], uri, "{path}");
            assert_eq!(schema["$schema"], DRAFT, "{path}");
            resources = resources.add(uri, schema).unwrap();
        }
    }
    let registry = resources.prepare().unwrap();
    let mut validators = BTreeMap::new();
    for (path, schema) in &schemas {
        if path.ends_with(".schema.json") {
            validators.insert(
                (path.clone(), String::new()),
                compile(path, schema, &registry),
            );
            // A subschema may be exported for callers without being reachable from its root.
            if let Some(defs) = schema["$defs"].as_object() {
                for name in defs.keys() {
                    let key = name.replace('~', "~0").replace('/', "~1");
                    compile(
                        "tests/planned-definition-probe",
                        &json!({"$ref": format!("{ROOT_URI}{path}#/$defs/{key}")}),
                        &registry,
                    );
                }
            }
        } else if path.ends_with("-tools.json") {
            let mut names = BTreeSet::new();
            for (index, tool) in schema.as_array().unwrap().iter().enumerate() {
                assert!(
                    names.insert(tool["name"].as_str().unwrap()),
                    "{path}: duplicate tool"
                );
                for field in ["inputSchema", "outputSchema"] {
                    let pointer = format!("/{index}/{field}");
                    validators.insert(
                        (path.clone(), pointer),
                        compile(path, &tool[field], &registry),
                    );
                }
            }
        }
    }
    let packet_contract = (
        "schemas/planned/work-packets.schema.json".to_owned(),
        String::new(),
    );
    validators[&packet_contract]
        .validate(&schemas["schemas/planned/work-packets.json"])
        .expect("implementation manifest must satisfy the work packet contract");

    let mut examples = BTreeMap::new();
    for (path, document) in documents(Path::new("tests/fixtures/planned")) {
        if !path.ends_with("/cases.json") {
            continue;
        }
        for (index, case) in document.as_array().unwrap().iter().enumerate() {
            let key = (
                case["schema"].as_str().unwrap().to_owned(),
                case["pointer"].as_str().unwrap().to_owned(),
            );
            let expected = case["valid"].as_bool().unwrap();
            let validator = validators
                .get(&key)
                .unwrap_or_else(|| panic!("{path} case {index}: unknown contract {key:?}"));
            let instance = case.get("value").unwrap();
            assert_eq!(
                validator.is_valid(instance),
                expected,
                "{path} case {index} {key:?}: {:?}",
                validator.validate(instance).err()
            );
            examples
                .entry(key)
                .or_insert_with(BTreeSet::new)
                .insert(expected);
        }
    }
    for key in validators.keys() {
        assert_eq!(
            examples.get(key),
            Some(&BTreeSet::from([false, true])),
            "Missing example for {key:?}"
        );
    }
}

fn list(value: &Value) -> impl Iterator<Item = &str> {
    value
        .as_array()
        .unwrap()
        .iter()
        .map(|item| item.as_str().unwrap())
}

#[test]
fn work_packets_cover_roadmap_sources_and_have_acyclic_dependencies() {
    let schemas = documents(Path::new("schemas/planned"));
    let manifest = &schemas["schemas/planned/work-packets.json"];
    let scope = manifest["scope"].as_object().unwrap();
    let mut anchors = BTreeSet::new();
    for (id, source) in scope {
        let path = source["source"].as_str().unwrap();
        let content = fs::read_to_string(Path::new(env!("MCP_REAPER_ROOT")).join(path)).unwrap();
        let anchor = source["anchor"].as_str().unwrap();
        assert_eq!(
            content.matches(anchor).count(),
            1,
            "{id}: missing or ambiguous source anchor"
        );
        anchors.insert((path, anchor));
    }
    let todo = fs::read_to_string(Path::new(env!("MCP_REAPER_ROOT")).join("TODO.md")).unwrap();
    for line in todo.lines() {
        if let Some(remaining) = line.strip_prefix("- [ ] ") {
            assert!(
                anchors.contains(&("TODO.md", remaining)),
                "Unassigned roadmap bullet: {remaining}"
            );
        }
    }
    let workflows = todo
        .split_once("## 5.")
        .unwrap()
        .1
        .split_once("## 6.")
        .unwrap()
        .0;
    for row in workflows.lines().filter(|line| line.starts_with("| ")) {
        let area = row.split('|').nth(1).unwrap().trim();
        if area != "Area" && area != "---" {
            assert!(
                anchors.contains(&("TODO.md", format!("| {area} |").as_str())),
                "Unassigned workflow: {area}"
            );
        }
    }

    let mut dependencies = BTreeMap::new();
    let mut assigned = BTreeSet::new();
    let mut contract_paths = BTreeSet::new();
    for packet in manifest["packets"].as_array().unwrap() {
        let id = packet["id"].as_str().unwrap();
        assert!(
            Path::new(env!("MCP_REAPER_ROOT"))
                .join(packet["document"].as_str().unwrap())
                .is_file(),
            "{id}: no implementation plan"
        );
        for area in list(&packet["covers"]) {
            assert!(scope.contains_key(area), "{id}: unknown scope {area}");
            assigned.insert(area);
        }
        for path in list(&packet["contracts"]) {
            assert!(schemas.contains_key(path), "{id}: missing contract {path}");
            contract_paths.insert(path);
        }
        assert!(
            dependencies
                .insert(id, list(&packet["depends_on"]).collect::<BTreeSet<_>>())
                .is_none(),
            "Duplicate {id}"
        );
    }
    assert_eq!(assigned.len(), scope.len(), "Unassigned scope");
    for path in schemas
        .keys()
        .filter(|path| path.ends_with(".schema.json") || path.ends_with("-tools.json"))
    {
        if !path.ends_with("/work-packets.schema.json") {
            assert!(
                contract_paths.contains(path.as_str()),
                "Contract without an owning packet: {path}"
            );
        }
    }
    while !dependencies.is_empty() {
        let next = dependencies
            .iter()
            .find(|(_, deps)| deps.is_empty())
            .map(|(&id, _)| id)
            .unwrap_or_else(|| panic!("Cycle or unknown dependency: {dependencies:?}"));
        dependencies.remove(next);
        for remaining in dependencies.values_mut() {
            remaining.remove(next);
        }
    }
}
