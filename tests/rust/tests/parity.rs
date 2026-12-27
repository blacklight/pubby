//! Rust/Python SDK parity harness — mirrors `tests/python/test_parity.py`.
//!
//! Iterates the shared fixtures under `tests/fixtures/parity/` and checks
//! that parsing and building produce the canonical, key-order-independent
//! JSON output in both SDKs. Every fixture `kind` and `builder` must be
//! handled here and in the Python harness; adding a case to a fixture
//! without support in one of the harnesses fails CI.
//!
//! Fixture conventions:
//!
//! - `@context` is stripped recursively from actual output before
//!   comparison (both SDKs emit the same `AP_CONTEXT`; embedding it in
//!   every fixture would be noise).
//! - `*_roundtrip` cases parse `input` through the model and compare the
//!   re-emitted document with `expected`.
//! - `build_activity` cases call the named module-level builder with the
//!   given `args` and compare with `expected`.
//! - `actor_document` cases build a handler from the given `config` (an
//!   `ActorConfig` JSON object) with the shared test key
//!   (`tests/fixtures/parity/test_key.pem`) and compare the emitted actor
//!   document with `expected`.
//! - `inbox_interaction` cases process `activities` in order through a
//!   fresh handler (signature verification skipped, `cached_actors`
//!   pre-seeded so no HTTP happens) and compare the final stored
//!   interactions across `query_targets` with `expected` — a list of
//!   `{"target", "interaction_type"}` entries.
//! - `activity_vocabulary` cases embed each type in `types` in an
//!   `Announce` (without `actor`/`object` keys, so only vocabulary
//!   membership drives the classification) and compare the sorted list
//!   of types stored as boosts with `expected`. This pins the nested-
//!   activity vocabulary — the full ActivityStreams activity list,
//!   which both SDKs duplicate — so the two implementations cannot
//!   drift.

use std::sync::Arc;

use pubby_sdk::crypto::load_private_key;
use pubby_sdk::handlers::HandlerOptions;
use pubby_sdk::storage::file::FileActivityPubStorage;
use pubby_sdk::{
    build_announce_activity_nested, build_dislike_activity, build_follow_activity, Activity,
    ActivityPubHandler, Actor, ActorConfig, InteractionStatus, InteractionType, Object,
};
use serde_json::{json, Value};

fn fixtures_dir() -> std::path::PathBuf {
    std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../fixtures/parity")
}

fn test_key_pem() -> String {
    std::fs::read_to_string(fixtures_dir().join("test_key.pem")).unwrap()
}

fn make_test_handler(dir: &std::path::Path, config: &Value) -> Arc<ActivityPubHandler> {
    let storage = Arc::new(FileActivityPubStorage::new(dir, true).unwrap());
    let key = load_private_key(&test_key_pem()).unwrap();
    let cfg = ActorConfig::from_json(config).unwrap();
    let opts = HandlerOptions {
        async_delivery: false,
        ..HandlerOptions::default()
    };
    Arc::new(ActivityPubHandler::new(storage, cfg, key, opts).unwrap())
}

/// Process the case's activities through a fresh handler on file storage
/// and return the final interaction state as a list of
/// `{"target", "interaction_type"}` objects, sorted for comparison.
fn run_inbox_case(case: &Value) -> Value {
    let dir = tempfile::tempdir().unwrap();
    let config = json!({
        "base_url": "https://blog.example.com",
        "username": "blog",
    });
    let handler = make_test_handler(dir.path(), &config);
    if let Some(actors) = case.get("cached_actors").and_then(|v| v.as_object()) {
        for (actor_id, doc) in actors {
            handler
                .storage
                .cache_remote_actor(actor_id, doc, None)
                .unwrap();
        }
    }
    for activity in case["activities"].as_array().unwrap() {
        handler
            .process_inbox_activity(activity, "POST", "/ap/inbox", None, None, true)
            .unwrap();
    }
    let mut found = Vec::new();
    for target in case["query_targets"].as_array().unwrap() {
        let target = target.as_str().unwrap();
        for interaction in handler
            .storage
            .get_interactions(target, None, InteractionStatus::Confirmed)
            .unwrap()
        {
            found.push(json!({
                "target": interaction.target_resource,
                "interaction_type": interaction.interaction_type.as_str(),
            }));
        }
    }
    found.sort_by(|a, b| {
        (a["target"].as_str(), a["interaction_type"].as_str())
            .cmp(&(b["target"].as_str(), b["interaction_type"].as_str()))
    });
    Value::Array(found)
}

/// Strip `@context` recursively (see the module docs).
fn strip_context(value: &Value) -> Value {
    match value {
        Value::Object(map) => map
            .iter()
            .filter(|(k, _)| k.as_str() != "@context")
            .map(|(k, v)| (k.clone(), strip_context(v)))
            .collect(),
        Value::Array(items) => Value::Array(items.iter().map(strip_context).collect()),
        v => v.clone(),
    }
}

/// Canonical key-sorted JSON for comparison.
fn canonical(value: &Value) -> String {
    fn write_sorted(v: &Value, out: &mut String) {
        match v {
            Value::Object(map) => {
                let mut keys: Vec<&String> = map.keys().collect();
                keys.sort();
                out.push('{');
                for (i, k) in keys.iter().enumerate() {
                    if i > 0 {
                        out.push(',');
                    }
                    out.push_str(&serde_json::to_string(k).unwrap());
                    out.push(':');
                    write_sorted(&map[*k], out);
                }
                out.push('}');
            }
            Value::Array(items) => {
                out.push('[');
                for (i, item) in items.iter().enumerate() {
                    if i > 0 {
                        out.push(',');
                    }
                    write_sorted(item, out);
                }
                out.push(']');
            }
            _ => out.push_str(&serde_json::to_string(v).unwrap()),
        }
    }
    let mut out = String::new();
    write_sorted(&strip_context(value), &mut out);
    out
}

fn opt_strings(value: Option<&Value>) -> Option<Vec<String>> {
    value.map(|v| {
        v.as_array()
            .unwrap()
            .iter()
            .map(|s| s.as_str().unwrap().to_string())
            .collect()
    })
}

fn run_case(kind: &str, case: &Value) -> Value {
    match kind {
        "object_roundtrip" => Object::from_json(&case["input"]).to_json(),
        "activity_roundtrip" => Activity::from_json(&case["input"]).to_json(),
        "actor_roundtrip" => Actor::from_json(&case["input"]).to_json(),
        "build_activity" => {
            let args = &case["args"];
            let actor_id = args["actor_id"].as_str().unwrap();
            let to = opt_strings(args.get("to"));
            let cc = opt_strings(args.get("cc"));
            let activity_id = args.get("activity_id").and_then(|v| v.as_str());
            let published = args.get("published").map(|p| json!(p.as_str().unwrap()));
            match case["builder"].as_str().unwrap() {
                "build_announce_activity_nested" => build_announce_activity_nested(
                    actor_id,
                    &args["object"],
                    to,
                    cc,
                    activity_id,
                    published.as_ref(),
                    None,
                ),
                "build_dislike_activity" => build_dislike_activity(
                    actor_id,
                    args["object_id"].as_str().unwrap(),
                    to,
                    cc,
                    activity_id,
                    published.as_ref(),
                    None,
                ),
                "build_follow_activity" => build_follow_activity(
                    actor_id,
                    args["object_id"].as_str().unwrap(),
                    to,
                    cc,
                    activity_id,
                    published.as_ref(),
                    None,
                ),
                other => panic!("unknown builder: {other}"),
            }
        }
        "interaction_mapping" => {
            match InteractionType::from_activity_type(case["input"].as_str().unwrap()) {
                Some(t) => json!(t.as_str()),
                None => Value::Null,
            }
        }
        "actor_document" => {
            let dir = tempfile::tempdir().unwrap();
            let handler = make_test_handler(dir.path(), &case["config"]);
            handler.get_actor_document()
        }
        "inbox_interaction" => run_inbox_case(case),
        "proof_verification" => run_proof_case(case),
        "activity_vocabulary" => run_vocabulary_case(case),
        other => panic!("unknown fixture kind: {other}"),
    }
}

/// Verify the case's embedded proof against the pre-seeded actor
/// documents and return `"valid"`/`"invalid"`.
fn run_proof_case(case: &Value) -> Value {
    use pubby_sdk::crypto::proofs::verify_embedded_proof;
    use pubby_sdk::jsonld::ContextLoader;

    let cached = case
        .get("cached_actors")
        .and_then(|v| v.as_object())
        .unwrap();
    let fetch = move |actor_id: &str| cached.get(actor_id).cloned();
    let loader = ContextLoader::new(pubby_sdk::http::HttpClient::new(
        std::time::Duration::from_secs(10),
    ));
    match verify_embedded_proof(
        &case["activity"],
        case["expected_actor"].as_str().unwrap(),
        &fetch,
        &loader,
    ) {
        Ok(()) => json!("valid"),
        Err(_) => json!("invalid"),
    }
}

/// Classify each embedded type through a fresh handler and return the
/// sorted list of types stored as boosts. Types in the activity
/// vocabulary are dropped; bare object types are stored.
fn run_vocabulary_case(case: &Value) -> Value {
    let target = "https://blog.example.com/objects/vocab";
    let mut stored = Vec::new();
    for type_name in case["types"].as_array().unwrap() {
        let type_name = type_name.as_str().unwrap();
        let dir = tempfile::tempdir().unwrap();
        let config = json!({
            "base_url": "https://blog.example.com",
            "username": "blog",
        });
        let handler = make_test_handler(dir.path(), &config);
        if let Some(actors) = case.get("cached_actors").and_then(|v| v.as_object()) {
            for (actor_id, doc) in actors {
                handler
                    .storage
                    .cache_remote_actor(actor_id, doc, None)
                    .unwrap();
            }
        }
        let activity = json!({
            "id": "https://lemmy.example/c/selfhost/activities/announce-v",
            "type": "Announce",
            "actor": "https://lemmy.example/c/selfhost",
            "object": {"type": type_name, "id": target},
        });
        handler
            .process_inbox_activity(&activity, "POST", "/ap/inbox", None, None, true)
            .unwrap();
        let found = handler
            .storage
            .get_interactions(target, None, InteractionStatus::Confirmed)
            .unwrap();
        if !found.is_empty() {
            stored.push(type_name);
        }
    }
    stored.sort_unstable();
    Value::Array(stored.into_iter().map(Value::from).collect())
}

#[test]
fn test_parity_fixtures() {
    let dir = fixtures_dir();
    let mut total = 0;
    let mut entries: Vec<_> = std::fs::read_dir(&dir)
        .unwrap()
        .flatten()
        .map(|e| e.path())
        .filter(|p| p.extension().map(|x| x == "json").unwrap_or(false))
        .collect();
    entries.sort();
    assert!(!entries.is_empty(), "no parity fixtures found in {dir:?}");

    for path in entries {
        let doc: Value = serde_json::from_str(&std::fs::read_to_string(&path).unwrap()).unwrap();
        let kind = doc["kind"].as_str().unwrap();
        for case in doc["cases"].as_array().unwrap() {
            total += 1;
            let actual = run_case(kind, case);
            assert_eq!(
                canonical(&actual),
                canonical(&case["expected"]),
                "parity mismatch in {}::{}",
                path.file_name().unwrap().to_string_lossy(),
                case["name"].as_str().unwrap_or("?"),
            );
        }
    }
    // Guard against accidentally empty fixture files.
    assert!(total >= 10, "suspiciously few parity cases: {total}");
}
