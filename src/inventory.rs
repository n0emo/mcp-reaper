use std::collections::{BTreeSet, HashSet};
use std::fs::File;
use std::io::Read;
use std::path::Path;

use serde_json::{Map, Value, json};

use crate::bridge::Bridge;

const MAX_ARTIFACT_BYTES: u64 = 64 * 1024 * 1024;
const MAX_PAGE_BYTES: usize = 3 * 1024 * 1024;
const DEFAULT_LIMIT: usize = 50;

#[derive(Clone, Copy, PartialEq, Eq)]
enum Category {
    Apis,
    Actions,
    Extensions,
}

impl Category {
    fn name(self) -> &'static str {
        match self {
            Self::Apis => "apis",
            Self::Actions => "actions",
            Self::Extensions => "extensions",
        }
    }
}

fn artifact_name(revision: &str) -> Result<String, String> {
    let valid = revision.len() == 38
        && revision
            .bytes()
            .enumerate()
            .all(|(position, byte)| match position {
                0 => byte == b'{',
                9 | 14 | 19 | 24 => byte == b'-',
                37 => byte == b'}',
                _ => byte.is_ascii_hexdigit(),
            });
    if !valid {
        return Err("Invalid REAPER inventory revision.".into());
    }
    Ok(format!("{}.json", revision[1..37].to_ascii_lowercase()))
}

fn read_catalog(
    directory: &Path,
    revision: &str,
    category: Category,
) -> Result<Map<String, Value>, String> {
    let path = directory.join(artifact_name(revision)?);
    let read_error = || format!("Unable to read REAPER inventory artifact {revision}.");
    let file = File::open(path).map_err(|_| read_error())?;
    let metadata = file.metadata().map_err(|_| read_error())?;
    if !metadata.is_file() || metadata.len() > MAX_ARTIFACT_BYTES {
        return Err(read_error());
    }
    let mut source = Vec::new();
    file.take(MAX_ARTIFACT_BYTES + 1)
        .read_to_end(&mut source)
        .map_err(|_| read_error())?;
    if source.len() as u64 > MAX_ARTIFACT_BYTES {
        return Err(read_error());
    }
    let mut artifact: Value = serde_json::from_slice(&source).map_err(|_| read_error())?;
    if artifact["schema_version"] != 1 || artifact["inventory"]["revision"] != revision {
        return Err(read_error());
    }
    let Some(Value::Object(catalog)) = artifact["catalogs"]
        .as_object_mut()
        .and_then(|catalogs| catalogs.remove(category.name()))
    else {
        return Err(read_error());
    };
    if catalog.values().any(|row| !row.is_object()) {
        return Err(read_error());
    }
    Ok(catalog)
}

fn action_identity(action: &Value) -> Option<String> {
    let section = action["section_id"].as_u64()?;
    let name = action["named_command"].as_str()?;
    Some(format!("{section:05}:{name}"))
}

fn ambiguous_actions(before: &Map<String, Value>, after: &Map<String, Value>) -> HashSet<String> {
    let mut ambiguous = HashSet::new();
    for catalog in [before, after] {
        let mut seen = HashSet::new();
        for identity in catalog.values().filter_map(action_identity) {
            if !seen.insert(identity.clone()) {
                ambiguous.insert(identity);
            }
        }
    }
    ambiguous
}

fn named_actions(catalog: Map<String, Value>, ambiguous: &HashSet<String>) -> Map<String, Value> {
    catalog
        .into_iter()
        .map(|(key, row)| {
            let identity = action_identity(&row).filter(|key| !ambiguous.contains(key));
            (identity.unwrap_or(key), row)
        })
        .collect()
}

fn api_equivalent(left: &Value, right: &Value) -> bool {
    let (Some(left), Some(right)) = (left.as_object(), right.as_object()) else {
        return left == right;
    };
    left.iter()
        .all(|(key, value)| key == "provenance" || right.get(key) == Some(value))
        && right
            .keys()
            .all(|key| key == "provenance" || left.contains_key(key))
}

fn field<'a>(row: Option<&'a Value>, key: &str) -> &'a Value {
    row.and_then(|row| row.get(key)).unwrap_or(&Value::Null)
}

fn discrepancies(row: Option<&Value>) -> &[Value] {
    field(row, "signature_discrepancies")
        .as_array()
        .map_or(&[], Vec::as_slice)
}

fn entry(id: &str, category: Category, before: Option<&Value>, after: Option<&Value>) -> Value {
    let change = match (before, after) {
        (None, _) => "added",
        (_, None) => "removed",
        _ => "changed",
    };
    let signature_changed = category == Category::Apis
        && (["signature", "parameters", "results"]
            .into_iter()
            .any(|key| field(before, key) != field(after, key))
            || discrepancies(before) != discrepancies(after));
    let deprecation_changed =
        category == Category::Apis && field(before, "deprecated") != field(after, "deprecated");
    json!({"id": id, "change": change, "before": before, "after": after,
        "signature_changed": signature_changed, "deprecation_changed": deprecation_changed})
}

fn changed(before: Option<&Value>, after: Option<&Value>, category: Category) -> bool {
    match (before, after) {
        (Some(left), Some(right)) if category == Category::Apis => !api_equivalent(left, right),
        _ => before != after,
    }
}

fn page(
    before: &Map<String, Value>,
    after: &Map<String, Value>,
    category: Category,
    offset: usize,
    limit: usize,
) -> Result<Value, String> {
    let ids: BTreeSet<_> = before.keys().chain(after.keys()).collect();
    let mut entries = Vec::new();
    let mut bytes = 0;
    let mut total = 0;
    for id in ids {
        let (left, right) = (before.get(id), after.get(id));
        if !changed(left, right, category) {
            continue;
        }
        if total >= offset && entries.len() < limit && bytes <= MAX_PAGE_BYTES {
            let change = entry(id, category, left, right);
            bytes += change.to_string().len() + 1;
            if bytes <= MAX_PAGE_BYTES {
                entries.push(change);
            } else if entries.is_empty() {
                return Err("An inventory difference exceeds the response size limit.".into());
            }
        }
        total += 1;
    }
    let next = offset + entries.len();
    Ok(json!({"total": total, "offset": offset, "entries": entries,
        "next_offset": (next < total).then_some(next)}))
}

pub fn compare(
    bridge: &Bridge,
    arguments: &Value,
    target: Option<&Value>,
) -> Result<Value, String> {
    let from_revision = arguments["from_revision"]
        .as_str()
        .ok_or("Expected from_revision.")?;
    let to_revision = arguments["to_revision"]
        .as_str()
        .ok_or("Expected to_revision.")?;
    let category = match arguments["category"].as_str() {
        Some("apis") => Category::Apis,
        Some("actions") => Category::Actions,
        Some("extensions") => Category::Extensions,
        _ => return Err("Invalid REAPER inventory category.".into()),
    };
    let offset = arguments["offset"].as_f64().unwrap_or(0.0) as usize;
    let limit = arguments["limit"]
        .as_f64()
        .map_or(DEFAULT_LIMIT, |limit| limit as usize);
    let directory = bridge.inventory_directory(target)?;
    let before = read_catalog(&directory, from_revision, category)?;
    let mut result = if from_revision == to_revision {
        json!({"total": 0, "offset": offset, "entries": [], "next_offset": null})
    } else {
        let after = read_catalog(&directory, to_revision, category)?;
        let (before, after) = if category == Category::Actions {
            let ambiguous = ambiguous_actions(&before, &after);
            (
                named_actions(before, &ambiguous),
                named_actions(after, &ambiguous),
            )
        } else {
            (before, after)
        };
        page(&before, &after, category, offset, limit)?
    };
    result["from_revision"] = json!(from_revision);
    result["to_revision"] = json!(to_revision);
    result["category"] = json!(category.name());
    Ok(result)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn records(value: Value) -> Map<String, Value> {
        value.as_object().unwrap().clone()
    }

    #[test]
    fn artifact_lookup_requires_an_opaque_guid() {
        assert_eq!(
            artifact_name("{ABCDEF00-0001-0002-0003-000000000004}").unwrap(),
            "abcdef00-0001-0002-0003-000000000004.json"
        );
        assert!(artifact_name("../../outside").is_err());
        assert!(artifact_name("{ABCDEF00/0001-0002-0003-000000000004}").is_err());
    }

    #[test]
    fn differences_track_evidence_without_counting_provenance_only_changes() {
        let before = records(json!({
            "a": {"signature": "a()", "provenance": {"build": "7.85"}},
            "b": {"signature": "integer b()"},
            "c": {"deprecated": {"message": "Formerly deprecated."}}
        }));
        let after = records(json!({
            "a": {"signature": "a()", "provenance": {"build": "7.86"}},
            "b": {"signature": "string b()", "deprecated": {"message": "Deprecated."}}
        }));
        let first = page(&before, &after, Category::Apis, 0, 1).unwrap();
        assert_eq!(first["total"], 2);
        assert_eq!(first["next_offset"], 1);
        assert_eq!(first["entries"][0]["id"], "b");
        assert_eq!(first["entries"][0]["signature_changed"], true);
        assert_eq!(first["entries"][0]["deprecation_changed"], true);
        let second = page(&before, &after, Category::Apis, 1, 1).unwrap();
        assert_eq!(second["next_offset"], Value::Null);
        assert_eq!(second["entries"][0]["change"], "removed");
        assert_eq!(second["entries"][0]["after"], Value::Null);
    }

    #[test]
    fn named_actions_match_across_command_id_changes_and_ambiguous_names_use_ids() {
        let before = records(json!({
            "00000:0000000001": {"section_id": 0, "command_id": 1, "named_command": "_RS_ACTION"},
            "00001:0000000001": {"section_id": 1, "command_id": 1, "named_command": "_RS_ACTION"},
            "00001:0000000002": {"section_id": 1, "command_id": 2, "named_command": "_DUPLICATE"}
        }));
        let after = records(json!({
            "00000:0000000004": {"section_id": 0, "command_id": 4, "named_command": "_RS_ACTION"},
            "00001:0000000001": {"section_id": 1, "command_id": 1, "named_command": "_RS_ACTION"},
            "00001:0000000002": {"section_id": 1, "command_id": 2, "named_command": "_DUPLICATE"},
            "00001:0000000003": {"section_id": 1, "command_id": 3, "named_command": "_DUPLICATE"}
        }));
        let ambiguous = ambiguous_actions(&before, &after);
        let before = named_actions(before, &ambiguous);
        let after = named_actions(after, &ambiguous);
        let diff = page(&before, &after, Category::Actions, 0, 2).unwrap();
        assert_eq!(diff["total"], 2);
        assert_eq!(diff["entries"][0]["id"], "00000:_RS_ACTION");
        assert_eq!(diff["entries"][0]["change"], "changed");
        assert_eq!(diff["entries"][0]["after"]["command_id"], 4);
        assert_eq!(diff["entries"][1]["id"], "00001:0000000003");
        assert_eq!(diff["entries"][1]["change"], "added");
    }
}
