//! Inline JSON Schema references into a self-contained schema.
//!
//! The planned tool contracts split reusable definitions across files. MCP
//! clients may not have access to that registry, so a published tool schema
//! must not contain unresolved local or remote `$ref` values. This module
//! performs that expansion using only caller-supplied documents. It never
//! reads the filesystem or performs network requests.

use std::collections::{BTreeMap, BTreeSet};

use serde_json::{Map, Value};

const LOCAL_ROOT: &str = "https://mcp-reaper.local/";
const MAX_EXPANSION_DEPTH: usize = 256;

/// Materialize `schema` into a standalone schema.
///
/// `base_uri` identifies the document that contains `schema` (either a
/// registry URI such as `https://mcp-reaper.local/schemas/...` or a relative
/// path such as `schemas/...`). `documents` maps document identifiers to
/// already parsed schemas. Relative references are resolved against the
/// document that contains the reference, including references nested inside a
/// referenced document.
///
/// All references are recursively expanded. A reference cycle cannot be
/// represented without leaving a `$ref` in the result, so it is reported as an
/// error instead of being expanded forever. `$ref` siblings are retained as an
/// intersection by appending them to the target schema's `allOf` (or by using
/// the sibling schema directly when the target is `true`).
pub fn materialize(
    schema: &Value,
    base_uri: &str,
    documents: &BTreeMap<String, Value>,
) -> Result<Value, String> {
    if !schema.is_object() && !schema.is_boolean() {
        return Err(format!(
            "Schema root must be an object or boolean, got {}.",
            value_kind(schema)
        ));
    }

    let root_key = document_identifier(base_uri);
    let root = Document {
        key: &root_key,
        value: schema,
    };
    expand(schema, root, documents, &mut Vec::new(), 0)
}

#[derive(Clone, Copy)]
struct Document<'a> {
    key: &'a str,
    value: &'a Value,
}

struct Resolved<'a> {
    document: Document<'a>,
    value: &'a Value,
    cycle_key: String,
}

fn expand<'a>(
    value: &'a Value,
    document: Document<'a>,
    documents: &'a BTreeMap<String, Value>,
    stack: &mut Vec<String>,
    depth: usize,
) -> Result<Value, String> {
    if depth > MAX_EXPANSION_DEPTH {
        return Err(format!(
            "Schema reference expansion exceeded the depth limit of {MAX_EXPANSION_DEPTH} while expanding `{}`. This usually indicates an unrepresentable recursive `$ref`.",
            document.key
        ));
    }

    match value {
        Value::Array(items) => items
            .iter()
            .map(|item| expand(item, document, documents, stack, depth + 1))
            .collect::<Result<Vec<_>, _>>()
            .map(Value::Array),
        Value::Object(object) => {
            let Some(reference) = object.get("$ref") else {
                let mut expanded = Map::with_capacity(object.len());
                for (key, child) in object {
                    expanded.insert(
                        key.clone(),
                        expand(child, document, documents, stack, depth + 1)?,
                    );
                }
                return Ok(Value::Object(expanded));
            };

            let reference = reference.as_str().ok_or_else(|| {
                format!(
                    "`$ref` in document `{}` must be a string, got {}.",
                    document.key,
                    value_kind(&object["$ref"])
                )
            })?;
            let resolved = resolve_reference(reference, document, documents)?;

            if let Some(start) = stack.iter().position(|key| key == &resolved.cycle_key) {
                let mut cycle = stack[start..].to_vec();
                cycle.push(resolved.cycle_key.clone());
                return Err(format!(
                    "Recursive `$ref` is not representable as a standalone schema: {}.",
                    cycle.join(" -> ")
                ));
            }

            stack.push(resolved.cycle_key);
            let mut target = resolved.value.clone();
            strip_embedded_identity(&mut target);
            let expanded_target = expand(&target, resolved.document, documents, stack, depth + 1);
            stack.pop();
            let expanded_target = expanded_target?;

            let mut siblings = Map::with_capacity(object.len().saturating_sub(1));
            for (key, child) in object {
                if key == "$ref" {
                    continue;
                }
                siblings.insert(
                    key.clone(),
                    expand(child, document, documents, stack, depth + 1)?,
                );
            }

            if siblings.is_empty() {
                Ok(expanded_target)
            } else {
                intersect_with_siblings(
                    expanded_target,
                    Value::Object(siblings),
                    reference,
                    document.key,
                )
            }
        }
        other => Ok(other.clone()),
    }
}

fn resolve_reference<'a>(
    reference: &str,
    current: Document<'a>,
    documents: &'a BTreeMap<String, Value>,
) -> Result<Resolved<'a>, String> {
    let (resource, fragment) = match reference.split_once('#') {
        Some((resource, fragment)) => (resource, fragment),
        None => (reference, ""),
    };

    let (document, document_key) = if resource.is_empty() {
        (current, current.key.to_owned())
    } else {
        let resolved_resource = resolve_resource(current.key, resource);
        let (key, value) = lookup_document(&resolved_resource, documents).ok_or_else(|| {
            format!(
                "Unknown schema document `{resolved_resource}` referenced by `$ref` `{reference}` from `{}`. Only caller-supplied documents are available.",
                current.key
            )
        })?;
        (Document { key, value }, key.to_owned())
    };

    let (value, pointer) = resolve_fragment(document.value, fragment, reference, document.key)?;
    Ok(Resolved {
        document,
        value,
        cycle_key: format!("{document_key}#{pointer}"),
    })
}

fn resolve_fragment<'a>(
    document: &'a Value,
    fragment: &str,
    reference: &str,
    document_key: &str,
) -> Result<(&'a Value, String), String> {
    let decoded = percent_decode(fragment)
        .map_err(|error| format!("`$ref` `{reference}` from `{document_key}` contains {error}."))?;

    if decoded.is_empty() {
        return Ok((document, String::new()));
    }
    if !decoded.starts_with('/') {
        return Err(format!(
            "`$ref` `{reference}` from `{document_key}` uses unsupported fragment `#{fragment}`. Only JSON Pointer fragments are supported."
        ));
    }

    let tokens = decoded[1..]
        .split('/')
        .map(unescape_pointer_token)
        .collect::<Result<Vec<_>, _>>()
        .map_err(|error| format!("`$ref` `{reference}` from `{document_key}` contains {error}."))?;

    let mut current = document;
    let mut pointer = String::new();
    for token in &tokens {
        current = match current {
            Value::Object(object) => object.get(token).ok_or_else(|| {
                format!(
                    "`$ref` `{reference}` from `{document_key}` has no member `{token}` at `#{pointer}`."
                )
            })?,
            Value::Array(array) => {
                let index = parse_array_index(token, reference, document_key, &pointer)?;
                array.get(index).ok_or_else(|| {
                    format!(
                        "`$ref` `{reference}` from `{document_key}` points past the end of the array at `#{pointer}`."
                    )
                })?
            }
            other => {
                return Err(format!(
                    "`$ref` `{reference}` from `{document_key}` cannot traverse through {} at `#{pointer}`.",
                    value_kind(other)
                ));
            }
        };
        pointer.push('/');
        pointer.push_str(&escape_pointer_token(token));
    }

    Ok((current, pointer))
}

fn parse_array_index(
    token: &str,
    reference: &str,
    document_key: &str,
    pointer: &str,
) -> Result<usize, String> {
    if token == "-" {
        return Err(format!(
            "`$ref` `{reference}` from `{document_key}` uses the append-only array index `-` at `#{pointer}`."
        ));
    }
    if token.is_empty()
        || !token.bytes().all(|byte| byte.is_ascii_digit())
        || (token.len() > 1 && token.starts_with('0'))
    {
        return Err(format!(
            "`$ref` `{reference}` from `{document_key}` uses invalid array index `{token}` at `#{pointer}`."
        ));
    }
    token.parse::<usize>().map_err(|_| {
        format!(
            "`$ref` `{reference}` from `{document_key}` uses an array index that is too large at `#{pointer}`."
        )
    })
}

fn intersect_with_siblings(
    target: Value,
    siblings: Value,
    reference: &str,
    document_key: &str,
) -> Result<Value, String> {
    match target {
        Value::Bool(false) => Ok(Value::Bool(false)),
        Value::Bool(true) => Ok(siblings),
        Value::Object(mut target) => {
            if target.is_empty() {
                return Ok(siblings);
            }
            match target.get_mut("allOf") {
                Some(Value::Array(all_of)) => all_of.push(siblings),
                Some(other) => {
                    return Err(format!(
                        "`$ref` `{reference}` from `{document_key}` resolved to a schema whose `allOf` is {}, not an array.",
                        value_kind(other)
                    ));
                }
                None => {
                    target.insert("allOf".to_owned(), Value::Array(vec![siblings]));
                }
            }
            Ok(Value::Object(target))
        }
        other => Err(format!(
            "`$ref` `{reference}` from `{document_key}` resolved to {}, but a JSON Schema must be an object or boolean.",
            value_kind(&other)
        )),
    }
}

fn strip_embedded_identity(schema: &mut Value) {
    if let Some(object) = schema.as_object_mut() {
        // An embedded resource must not change the base URI of the standalone
        // result. Every reference is expanded below, so the identity has no
        // remaining purpose inside the inlined target.
        object.remove("$id");
        object.remove("$schema");
    }
}

fn resolve_resource(base: &str, reference: &str) -> String {
    if reference.is_empty() {
        return document_identifier(base);
    }
    if has_uri_scheme(reference) {
        return document_identifier(reference);
    }

    let base = document_identifier(base);
    let (prefix, base_path) = split_uri_prefix(&base);

    if reference.starts_with("//") {
        if !prefix.is_empty() {
            let scheme = prefix
                .split_once("://")
                .map_or(prefix, |(scheme, _)| scheme);
            return format!("{scheme}:{reference}");
        }
    }

    if reference.starts_with('/') {
        let normalized = normalize_path(reference);
        return format!("{prefix}{normalized}");
    }

    let directory = base_path
        .rfind('/')
        .map_or("", |index| &base_path[..=index]);
    let normalized = normalize_path(&format!("{directory}{reference}"));
    format!("{prefix}{normalized}")
}

fn document_identifier(uri: &str) -> String {
    uri.split_once('#')
        .map_or(uri, |(document, _)| document)
        .to_owned()
}

fn split_uri_prefix(uri: &str) -> (&str, &str) {
    let Some(scheme_end) = uri.find("://") else {
        return ("", uri);
    };
    let authority_start = scheme_end + 3;
    match uri[authority_start..].find('/') {
        Some(offset) => {
            let slash = authority_start + offset;
            (&uri[..slash], &uri[slash..])
        }
        None => (uri, ""),
    }
}

fn has_uri_scheme(value: &str) -> bool {
    let Some(colon) = value.find(':') else {
        return false;
    };
    let scheme = &value[..colon];
    let mut characters = scheme.chars();
    characters
        .next()
        .is_some_and(|first| first.is_ascii_alphabetic())
        && characters.all(|character| {
            character.is_ascii_alphanumeric() || matches!(character, '+' | '-' | '.')
        })
}

fn normalize_path(path: &str) -> String {
    let absolute = path.starts_with('/');
    let mut segments: Vec<&str> = Vec::new();
    for segment in path.split('/') {
        match segment {
            "" | "." => {}
            ".." => {
                if segments.last().is_some_and(|last| *last != "..") {
                    segments.pop();
                } else if !absolute {
                    segments.push("..");
                }
            }
            _ => segments.push(segment),
        }
    }
    let joined = segments.join("/");
    if absolute {
        format!("/{joined}")
    } else {
        joined
    }
}

fn lookup_document<'a>(
    resource: &str,
    documents: &'a BTreeMap<String, Value>,
) -> Option<(&'a str, &'a Value)> {
    let mut variants = BTreeSet::new();
    add_lookup_variants(resource, &mut variants);

    for variant in &variants {
        if let Some((key, value)) = documents.get_key_value(variant) {
            return Some((key, value));
        }
    }

    for (key, value) in documents {
        let mut key_variants = BTreeSet::new();
        add_lookup_variants(key, &mut key_variants);
        if variants
            .iter()
            .any(|variant| key_variants.contains(variant))
        {
            return Some((key, value));
        }

        if let Some(id) = value.get("$id").and_then(Value::as_str) {
            let mut id_variants = BTreeSet::new();
            add_lookup_variants(id, &mut id_variants);
            if variants.iter().any(|variant| id_variants.contains(variant)) {
                return Some((key, value));
            }
        }
    }

    None
}

fn add_lookup_variants(identifier: &str, variants: &mut BTreeSet<String>) {
    if identifier.is_empty() {
        return;
    }

    let forward_slashes = identifier.replace('\\', "/");
    variants.insert(forward_slashes.clone());

    let mut path = forward_slashes.as_str();
    if let Some(remaining) = path.strip_prefix(LOCAL_ROOT) {
        path = remaining;
        variants.insert(path.to_owned());
    }
    if let Some(remaining) = path.strip_prefix("file://") {
        path = remaining;
        variants.insert(path.to_owned());
    }
    while let Some(remaining) = path.strip_prefix("./") {
        path = remaining;
        variants.insert(path.to_owned());
    }
    if let Some(remaining) = path.strip_prefix('/') {
        variants.insert(remaining.to_owned());
    }

    variants.insert(format!("{LOCAL_ROOT}{path}"));

    if let Ok(decoded) = percent_decode(path) {
        variants.insert(decoded);
    }
}

fn percent_decode(input: &str) -> Result<String, String> {
    let bytes = input.as_bytes();
    let mut decoded = Vec::with_capacity(bytes.len());
    let mut index = 0;

    while index < bytes.len() {
        if bytes[index] == b'%' {
            if index + 2 >= bytes.len() {
                return Err("invalid percent-encoding".to_owned());
            }
            let high =
                hex_value(bytes[index + 1]).ok_or_else(|| "invalid percent-encoding".to_owned())?;
            let low =
                hex_value(bytes[index + 2]).ok_or_else(|| "invalid percent-encoding".to_owned())?;
            decoded.push((high << 4) | low);
            index += 3;
        } else {
            decoded.push(bytes[index]);
            index += 1;
        }
    }

    String::from_utf8(decoded).map_err(|_| "invalid UTF-8 percent-encoding".to_owned())
}

fn hex_value(byte: u8) -> Option<u8> {
    match byte {
        b'0'..=b'9' => Some(byte - b'0'),
        b'a'..=b'f' => Some(byte - b'a' + 10),
        b'A'..=b'F' => Some(byte - b'A' + 10),
        _ => None,
    }
}

fn unescape_pointer_token(token: &str) -> Result<String, String> {
    let mut unescaped = String::with_capacity(token.len());
    let mut characters = token.chars();
    while let Some(character) = characters.next() {
        if character != '~' {
            unescaped.push(character);
            continue;
        }
        match characters.next() {
            Some('0') => unescaped.push('~'),
            Some('1') => unescaped.push('/'),
            Some(other) => {
                return Err(format!("invalid JSON Pointer escape `~{other}`"));
            }
            None => return Err("invalid JSON Pointer escape `~` at end of token".to_owned()),
        }
    }
    Ok(unescaped)
}

fn escape_pointer_token(token: &str) -> String {
    token.replace('~', "~0").replace('/', "~1")
}

fn value_kind(value: &Value) -> &'static str {
    match value {
        Value::Null => "null",
        Value::Bool(_) => "a boolean",
        Value::Number(_) => "a number",
        Value::String(_) => "a string",
        Value::Array(_) => "an array",
        Value::Object(_) => "an object",
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use jsonschema::Validator;
    use serde_json::json;

    const ROOT_URI: &str = "https://mcp-reaper.local/";
    const PREFERENCE_CASES: &str =
        include_str!("../../../tests/fixtures/planned/preferences/cases.json");
    const ARTIFACT_CASES: &str =
        include_str!("../../../tests/fixtures/planned/artifacts/cases.json");

    fn planned_documents() -> BTreeMap<String, Value> {
        let mut documents = BTreeMap::new();
        macro_rules! embed {
            ($path:literal) => {{
                let value = serde_json::from_str(include_str!(concat!("../../../", $path)))
                    .unwrap_or_else(|error| panic!("{}: {error}", $path));
                documents.insert($path.to_owned(), value);
            }};
        }

        embed!("schemas/planned/preferences/preference-tools.json");
        embed!("schemas/planned/preferences/preference-contract.schema.json");
        embed!("schemas/planned/preferences/registry.schema.json");
        embed!("schemas/planned/preferences/qualification.schema.json");
        embed!("schemas/planned/evidence/profile.schema.json");
        embed!("schemas/planned/artifacts/artifact.schema.json");
        embed!("schemas/planned/artifacts/journal.schema.json");
        embed!("schemas/planned/artifacts/operations.schema.json");
        embed!("schemas/planned/artifacts/binary-writer.schema.json");
        embed!("schemas/planned/artifacts/analysis-worker.schema.json");
        documents
    }

    fn compile(schema: &Value, label: &str) -> Validator {
        jsonschema::draft202012::new(schema)
            .unwrap_or_else(|error| panic!("{label}: independent compilation failed: {error}"))
    }

    fn assert_no_references(value: &Value, location: &str) {
        match value {
            Value::Object(object) => {
                assert!(
                    !object.contains_key("$ref"),
                    "{location} still contains an unresolved `$ref`"
                );
                for (key, child) in object {
                    assert_no_references(child, &format!("{location}/{key}"));
                }
            }
            Value::Array(items) => {
                for (index, child) in items.iter().enumerate() {
                    assert_no_references(child, &format!("{location}/{index}"));
                }
            }
            _ => {}
        }
    }

    fn value_at_pointer<'a>(value: &'a Value, pointer: &str) -> &'a Value {
        let mut current = value;
        if pointer.is_empty() {
            return current;
        }
        for token in pointer.trim_start_matches('/').split('/') {
            assert!(!token.is_empty(), "empty token in test pointer {pointer}");
            let token = token.replace("~1", "/").replace("~0", "~");
            current = match current {
                Value::Object(object) => object
                    .get(&token)
                    .unwrap_or_else(|| panic!("missing object member {token} in {pointer}")),
                Value::Array(array) => array
                    .get(token.parse::<usize>().unwrap())
                    .unwrap_or_else(|| panic!("missing array item {token} in {pointer}")),
                other => panic!("cannot traverse {} in {pointer}", value_kind(other)),
            };
        }
        current
    }

    #[test]
    fn materializes_actual_planned_preference_and_artifact_contracts() {
        let documents = planned_documents();
        let mut validators = BTreeMap::<(String, String), Validator>::new();

        for (source, cases) in [
            ("preferences", PREFERENCE_CASES),
            ("artifacts", ARTIFACT_CASES),
        ] {
            let cases: Vec<Value> = serde_json::from_str(cases).unwrap();
            for (index, case) in cases.iter().enumerate() {
                let schema_path = case["schema"].as_str().unwrap();
                let pointer = case["pointer"].as_str().unwrap_or("");
                let key = (schema_path.to_owned(), pointer.to_owned());

                let validator = validators.entry(key).or_insert_with(|| {
                    let source_document = documents
                        .get(schema_path)
                        .unwrap_or_else(|| panic!("missing embedded document {schema_path}"));
                    let source_schema = value_at_pointer(source_document, pointer);
                    let base_uri = format!("{ROOT_URI}{schema_path}");
                    let materialized = materialize(source_schema, &base_uri, &documents)
                        .unwrap_or_else(|error| {
                            panic!("{schema_path}{pointer}: materialization failed: {error}")
                        });
                    assert_no_references(&materialized, schema_path);
                    if schema_path.ends_with("-tools.json") && pointer.ends_with("/inputSchema") {
                        assert_eq!(
                            materialized.get("type").and_then(Value::as_str),
                            Some("object"),
                            "{schema_path}{pointer}: materialized input must stay an object"
                        );
                        assert!(
                            materialized.get("properties").is_some(),
                            "{schema_path}{pointer}: materialized input must expose root properties"
                        );
                    }
                    compile(&materialized, &format!("{schema_path}{pointer}"))
                });

                let expected = case["valid"].as_bool().unwrap();
                let instance = &case["value"];
                assert_eq!(
                    validator.is_valid(instance),
                    expected,
                    "{source} case {index} {schema_path}{pointer}: {:?}",
                    validator.validate(instance).err()
                );
            }
        }
    }

    #[test]
    fn resolves_relative_path_bases_and_registry_uris_identically() {
        let documents = planned_documents();
        let tools: Value = serde_json::from_str(include_str!(
            "../../../schemas/planned/preferences/preference-tools.json"
        ))
        .unwrap();
        let schema = &tools[0]["inputSchema"];

        let by_path = materialize(
            schema,
            "schemas/planned/preferences/preference-tools.json",
            &documents,
        )
        .unwrap();
        let by_uri = materialize(
            schema,
            "https://mcp-reaper.local/schemas/planned/preferences/preference-tools.json",
            &documents,
        )
        .unwrap();

        assert_eq!(by_path, by_uri);
        assert_no_references(&by_path, "preference input");
        let validator = compile(&by_path, "relative preference input");
        assert!(validator.is_valid(&json!({
            "target": {"instance_id": "instance"},
        })));
    }

    #[test]
    fn preserves_ref_siblings_as_an_intersection() {
        let schema = json!({
            "$ref": "#/$defs/text",
            "minLength": 4,
            "$defs": {
                "text": {
                    "type": "string",
                    "minLength": 1,
                    "description": "base text"
                }
            }
        });

        let materialized = materialize(
            &schema,
            "https://mcp-reaper.local/sibling.schema.json",
            &BTreeMap::new(),
        )
        .unwrap();
        assert_no_references(&materialized, "siblings");
        assert_eq!(
            materialized.get("type").and_then(Value::as_str),
            Some("string"),
            "the referenced schema's root keywords should be preserved"
        );
        assert!(materialized.get("allOf").is_some_and(Value::is_array));

        let validator = compile(&materialized, "sibling intersection");
        assert!(!validator.is_valid(&json!("abc")));
        assert!(validator.is_valid(&json!("abcd")));
    }

    #[test]
    fn resolves_json_pointer_escapes_and_percent_encoding() {
        let mut documents = BTreeMap::new();
        documents.insert(
            "root.schema.json".to_owned(),
            json!({
                "$defs": {
                    "a/b": {"const": "slash"},
                    "t~x": {"const": "tilde"},
                    "a b": {"const": "space"}
                }
            }),
        );
        let base = "https://mcp-reaper.local/root.schema.json";

        for (reference, expected) in [
            ("root.schema.json#/$defs/a~1b", "slash"),
            ("root.schema.json#/$defs/t~0x", "tilde"),
            ("root.schema.json#/$defs/a%20b", "space"),
        ] {
            let materialized = materialize(&json!({"$ref": reference}), base, &documents)
                .unwrap_or_else(|error| panic!("{reference}: {error}"));
            assert_no_references(&materialized, reference);
            let validator = compile(&materialized, reference);
            assert!(validator.is_valid(&json!(expected)), "{reference}");
            assert!(!validator.is_valid(&json!("wrong")), "{reference}");
        }

        let error = materialize(
            &json!({"$ref": "root.schema.json#/$defs/a~2b"}),
            base,
            &documents,
        )
        .unwrap_err();
        assert!(error.contains("invalid JSON Pointer escape"), "{error}");
    }

    #[test]
    fn reports_unknown_documents_and_missing_pointers() {
        let error = materialize(
            &json!({"$ref": "missing.schema.json#/$defs/value"}),
            "https://mcp-reaper.local/schemas/planned/preferences/tool.json",
            &BTreeMap::new(),
        )
        .unwrap_err();
        assert!(error.contains("Unknown schema document"), "{error}");
        assert!(error.contains("missing.schema.json"), "{error}");
        assert!(error.contains("tool.json"), "{error}");

        let mut documents = BTreeMap::new();
        documents.insert("known.schema.json".to_owned(), json!({"$defs": {}}));
        let error = materialize(
            &json!({"$ref": "known.schema.json#/$defs/absent"}),
            "https://mcp-reaper.local/root.schema.json",
            &documents,
        )
        .unwrap_err();
        assert!(error.contains("no member `absent`"), "{error}");
    }

    #[test]
    fn reports_recursive_references_clearly() {
        let mut documents = BTreeMap::new();
        documents.insert("a.schema.json".to_owned(), json!({"$ref": "b.schema.json"}));
        documents.insert("b.schema.json".to_owned(), json!({"$ref": "a.schema.json"}));

        let error = materialize(
            &json!({"$ref": "a.schema.json"}),
            "https://mcp-reaper.local/a.schema.json",
            &documents,
        )
        .unwrap_err();
        assert!(
            error.contains("Recursive `$ref` is not representable"),
            "{error}"
        );
        assert!(error.contains("a.schema.json"), "{error}");
        assert!(error.contains("b.schema.json"), "{error}");

        let error = materialize(
            &json!({
                "$ref": "#/$defs/node",
                "$defs": {"node": {"$ref": "#/$defs/node"}}
            }),
            "https://mcp-reaper.local/self.schema.json",
            &BTreeMap::new(),
        )
        .unwrap_err();
        assert!(
            error.contains("Recursive `$ref` is not representable"),
            "{error}"
        );
        assert!(error.contains("self.schema.json"), "{error}");
    }

    #[test]
    fn repeated_references_are_not_mistaken_for_cycles() {
        let schema = json!({
            "type": "object",
            "properties": {
                "first": {"$ref": "#/$defs/positive"},
                "second": {"$ref": "#/$defs/positive"}
            },
            "required": ["first", "second"],
            "additionalProperties": false,
            "$defs": {
                "positive": {"type": "integer", "minimum": 1}
            }
        });

        let materialized = materialize(
            &schema,
            "https://mcp-reaper.local/repeated.schema.json",
            &BTreeMap::new(),
        )
        .unwrap();
        assert_no_references(&materialized, "repeated");

        let validator = compile(&materialized, "repeated references");
        assert!(validator.is_valid(&json!({"first": 1, "second": 2})));
        assert!(!validator.is_valid(&json!({"first": 1, "second": 0})));
    }

    #[test]
    fn boolean_ref_targets_keep_intersection_semantics() {
        let mut documents = BTreeMap::new();
        documents.insert(
            "boolean.schema.json".to_owned(),
            json!({"$defs": {"yes": true, "no": false}}),
        );
        let base = "https://mcp-reaper.local/boolean.schema.json";

        let always = materialize(
            &json!({"$ref": "boolean.schema.json#/$defs/yes", "minLength": 2}),
            base,
            &documents,
        )
        .unwrap();
        assert_eq!(always, json!({"minLength": 2}));

        let never = materialize(
            &json!({"$ref": "boolean.schema.json#/$defs/no", "minLength": 2}),
            base,
            &documents,
        )
        .unwrap();
        assert_eq!(never, Value::Bool(false));
    }
}
