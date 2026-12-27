//! Integration tests for the pubby Rust crate — mirror the key Python
//! test coverage (model, collections, signatures, storage, handlers).

use std::collections::HashMap;
use std::sync::Arc;

use pubby_sdk::crypto::{
    export_private_key_pem, export_public_key_pem, generate_rsa_keypair, load_private_key,
    load_public_key, sign_request, verify_request,
};
use pubby_sdk::handlers::HandlerOptions;
use pubby_sdk::server::{dispatch, DispatchOptions, DispatchRequest};
use pubby_sdk::storage::file::FileActivityPubStorage;
use pubby_sdk::*;
use serde_json::{json, Value};

fn make_config() -> ActorConfig {
    ActorConfig::from_json(&json!({
        "base_url": "https://blog.example.com",
        "username": "blog",
        "name": "Test Blog",
        "summary": "A test blog",
        "icon_url": "https://blog.example.com/icon.png",
        "image_url": "https://blog.example.com/banner.png",
    }))
    .unwrap()
}

fn make_handler(dir: &tempfile::TempDir) -> Arc<ActivityPubHandler> {
    let storage = Arc::new(FileActivityPubStorage::new(dir.path(), true).unwrap());
    let (priv_key, _) = generate_rsa_keypair(2048).unwrap();
    let opts = HandlerOptions {
        async_delivery: false,
        ..HandlerOptions::default()
    };
    Arc::new(ActivityPubHandler::new(storage, make_config(), priv_key, opts).unwrap())
}

#[test]
fn test_ordered_collection() {
    let doc = ordered_collection(
        "https://e.com/users/a/following",
        &[json!("https://r.com/u/1")],
        None,
    );
    assert_eq!(doc["type"], "OrderedCollection");
    assert_eq!(doc["totalItems"], 1);
    assert_eq!(doc["orderedItems"][0], "https://r.com/u/1");
    assert_eq!(doc["@context"], *AP_CONTEXT);
}

#[test]
fn test_ordered_collection_index_and_page() {
    let idx = ordered_collection_index("https://e.com/u/a/outbox", 45, 20, None);
    assert_eq!(idx["first"], "https://e.com/u/a/outbox?page=1");
    assert_eq!(idx["last"], "https://e.com/u/a/outbox?page=3");
    let page = ordered_collection_page("https://e.com/u/a/outbox", 2, 45, &[json!("x")], 20, None);
    assert_eq!(page["type"], "OrderedCollectionPage");
    assert_eq!(page["prev"], "https://e.com/u/a/outbox?page=1");
    assert_eq!(page["next"], "https://e.com/u/a/outbox?page=3");
}

#[test]
fn test_activity_type_from_raw() {
    assert_eq!(ActivityType::from_raw("create"), Some(ActivityType::Create));
    assert_eq!(
        ActivityType::from_raw(" QUOTEREQUEST "),
        Some(ActivityType::QuoteRequest)
    );
    assert_eq!(ActivityType::from_raw("nope"), None);
}

#[test]
fn test_object_roundtrip() {
    let mut obj = Object::new("https://e.com/o/1");
    obj.content = "<p>hi</p>".into();
    obj.to = vec![AS_PUBLIC.to_string()];
    let doc = obj.to_json();
    assert_eq!(doc["type"], "Note");
    assert_eq!(doc["to"][0], AS_PUBLIC);
    let back = Object::from_json(&doc);
    assert_eq!(back.id, "https://e.com/o/1");
}

#[test]
fn test_object_interaction_collections_roundtrip() {
    let mut obj = Object::new("https://e.com/o/1");
    let replies = json!({
        "id": "https://e.com/o/1/replies",
        "type": "OrderedCollection",
        "totalItems": 3,
        "first": "https://e.com/o/1/replies?page=1",
    });
    obj.replies = Some(replies.clone());
    obj.likes = Some(json!({"id": "https://e.com/o/1/likes", "totalItems": 5}));
    obj.shares = Some(json!("https://e.com/o/1/shares"));

    let doc = obj.to_json();
    assert_eq!(doc["replies"], replies);
    assert_eq!(doc["likes"]["totalItems"], 5);
    assert_eq!(doc["shares"], "https://e.com/o/1/shares");
    assert!(doc.get("quotes").is_none());

    let back = Object::from_json(&doc);
    assert_eq!(back.replies, Some(replies));
    assert_eq!(back.likes.unwrap()["totalItems"], 5);
    assert_eq!(back.shares.unwrap(), "https://e.com/o/1/shares");
    assert!(back.quotes.is_none());
}

#[test]
fn test_signature_roundtrip() {
    let (priv_key, pub_key) = generate_rsa_keypair(2048).unwrap();
    let body = b"{\"hello\":\"world\"}";
    let headers = sign_request(
        &priv_key,
        "https://a.com/actor#main-key",
        "POST",
        "https://b.com/inbox",
        Some(body),
        &Default::default(),
    )
    .unwrap();
    assert!(headers.contains_key("Signature"));
    assert!(headers.contains_key("Digest"));
    assert!(verify_request(&pub_key, "POST", "/inbox", &headers, Some(body)).unwrap());
    // Tampered body must fail digest check
    assert!(verify_request(&pub_key, "POST", "/inbox", &headers, Some(b"bad")).is_err());
}

#[test]
fn test_key_pem_roundtrip() {
    let (priv_key, pub_key) = generate_rsa_keypair(2048).unwrap();
    let priv_pem = export_private_key_pem(&priv_key).unwrap();
    let pub_pem = export_public_key_pem(&pub_key).unwrap();
    assert!(priv_pem.contains("PRIVATE KEY"));
    assert!(pub_pem.contains("PUBLIC KEY"));
    let _ = load_private_key(&priv_pem).unwrap();
    let _ = load_public_key(&pub_pem).unwrap();
}

#[test]
fn test_key_pem_tolerates_envelope_noise() {
    let (priv_key, pub_key) = generate_rsa_keypair(2048).unwrap();
    let priv_pem = export_private_key_pem(&priv_key).unwrap();
    let pub_pem = export_public_key_pem(&pub_key).unwrap();
    // Akkoma-style `publicKeyPem` envelopes: trailing blank lines,
    // CRLF line endings, or text outside the encapsulation block.
    for variant in [
        format!("{pub_pem}\n"),
        pub_pem.replace('\n', "\r\n"),
        format!("preamble\n{pub_pem}\n\n"),
    ] {
        let parsed = load_public_key(&variant).expect("public key should parse");
        assert_eq!(export_public_key_pem(&parsed).unwrap(), pub_pem);
    }
    for variant in [format!("{priv_pem}\n"), priv_pem.replace('\n', "\r\n")] {
        let parsed = load_private_key(&variant).expect("private key should parse");
        assert_eq!(export_private_key_pem(&parsed).unwrap(), priv_pem);
    }
}

#[test]
fn test_moderation() {
    assert_eq!(normalize_domain("HTTPS://Example.COM:443/x"), "example.com");
    assert_eq!(extract_domain("https://a.b/users/alice"), "a.b");
    assert!(is_domain_blocked(
        "evil.com",
        None,
        Some(&["evil.com".into()])
    ));
    assert!(is_domain_blocked("x.com", Some(&["ok.com".into()]), None));
    assert!(!is_domain_blocked("ok.com", Some(&["ok.com".into()]), None));
}

#[test]
fn test_audience() {
    let doc = json!({"to": [AS_PUBLIC], "cc": "https://e.com/u/1", "bto": 42});
    assert!(is_public(&doc));
    let a = addressees(&doc);
    assert!(a.contains(AS_PUBLIC));
    assert!(a.contains("https://e.com/u/1"));
    let mentions = mentioned_actors(&json!({
        "tag": [{"type": "Mention", "href": "https://e.com/u/1"},
                {"type": "Hashtag", "name": "#x"}]
    }));
    assert_eq!(mentions, vec!["https://e.com/u/1"]);
}

#[test]
fn test_attribution() {
    assert!(validate_attribution(
        "https://a.com/u/1",
        &json!({
            "id": "https://a.com/o/1", "attributedTo": "https://a.com/u/1"
        })
    )
    .is_ok());
    assert!(validate_attribution(
        "https://a.com/u/1",
        &json!({
            "id": "https://b.com/o/1"
        })
    )
    .is_err());
    assert!(validate_attribution(
        "https://a.com/u/1",
        &json!({
            "attributedTo": "https://a.com/u/2"
        })
    )
    .is_err());
}

#[test]
fn test_content_rendering() {
    let rendered = render_post_html("Check https://example.com. And #Rust #lang!", |tag| {
        format!("https://e.com/tags/{tag}")
    });
    assert!(rendered
        .html
        .contains("<a href=\"https://example.com\">example.com</a>"));
    assert!(rendered.html.contains("rel=\"tag\""));
    assert_eq!(rendered.hashtags, vec!["rust", "lang"]);
    assert_eq!(format_duration(3723.0).unwrap(), "PT1H2M3S");
    assert!(format_duration(f64::NAN).is_err());
    assert_eq!(parse_duration(&json!("PT1H2M3S")), Some(3723.0));
    assert_eq!(parse_duration(&json!(63.9)), Some(63.9));
    assert_eq!(parse_duration(&json!("PT")), None);
    let link = render_verified_link("https://e.com/me", None);
    assert!(link.contains("rel=\"me\""));
}

#[test]
fn test_rate_limiter() {
    let rl = RateLimiter::new(2, std::time::Duration::from_secs(60));
    assert!(rl.check("1.2.3.4").is_ok());
    assert!(rl.check("1.2.3.4").is_ok());
    assert!(rl.check("1.2.3.4").is_err());
    assert!(rl.is_allowed("5.6.7.8"));
    rl.reset(Some("1.2.3.4"));
    assert!(rl.check("1.2.3.4").is_ok());
}

#[test]
fn test_quotes() {
    assert_eq!(
        extract_quote_target(&json!({"quoteUri": "https://e.com/o/1"})),
        Some("https://e.com/o/1".to_string())
    );
    let mut obj = json!({"id": "x"});
    set_quote_target(&mut obj, "https://e.com/o/1");
    assert_eq!(obj["quote"], "https://e.com/o/1");
    allow_public_quotes(&mut obj);
    assert!(obj["interactionPolicy"]["canQuote"]["automaticApproval"][0]
        .as_str()
        .unwrap()
        .contains("Public"));
}

#[test]
fn test_file_storage() {
    let dir = tempfile::tempdir().unwrap();
    let storage = FileActivityPubStorage::new(dir.path(), true).unwrap();
    assert_eq!(storage.schema_version(), 4);

    let follower = Follower {
        actor_id: "https://r.com/u/1".into(),
        inbox: "https://r.com/u/1/inbox".into(),
        shared_inbox: "https://r.com/inbox".into(),
        followed_at: Some(chrono::Utc::now()),
        actor_data: Default::default(),
        target_actor_id: "https://blog.example.com/ap/actor".into(),
    };
    storage.store_follower(&follower).unwrap();
    let followers = storage
        .get_followers(Some("https://blog.example.com/ap/actor"))
        .unwrap();
    assert_eq!(followers.len(), 1);
    assert_eq!(followers[0].inbox, "https://r.com/u/1/inbox");

    let mut interaction = Interaction::new(
        "https://r.com/u/1",
        "https://blog.example.com/posts/1",
        InteractionType::Like,
    );
    interaction.object_id = "https://r.com/status/9".into();
    storage.store_interaction(&interaction).unwrap();
    let found = storage
        .get_interaction_by_object_id("https://r.com/status/9", InteractionStatus::Confirmed)
        .unwrap();
    assert!(found.is_some());

    storage
        .store_activity("https://e.com/a/1", &json!({"type": "Create"}))
        .unwrap();
    let activities = storage.get_activities(10, 0).unwrap();
    assert_eq!(activities.len(), 1);

    storage
        .cache_remote_actor(
            "https://r.com/u/1",
            &json!({"id": "https://r.com/u/1"}),
            None,
        )
        .unwrap();
    let cached = storage
        .get_cached_actor("https://r.com/u/1", 86400.0)
        .unwrap();
    assert_eq!(cached.unwrap()["id"], "https://r.com/u/1");

    storage
        .remove_follower("https://r.com/u/1", "https://blog.example.com/ap/actor")
        .unwrap();
    assert!(storage.get_followers(None).unwrap().is_empty());
}

#[test]
fn test_sqlite_storage() {
    let storage = pubby_sdk::storage::db::SqliteActivityPubStorage::new(":memory:").unwrap();
    let follower = Follower {
        actor_id: "https://r.com/u/1".into(),
        inbox: "https://r.com/u/1/inbox".into(),
        shared_inbox: "".into(),
        followed_at: Some(chrono::Utc::now()),
        actor_data: Default::default(),
        target_actor_id: "https://blog.example.com/ap/actor".into(),
    };
    storage.store_follower(&follower).unwrap();
    assert_eq!(storage.get_followers(None).unwrap().len(), 1);
    let mut i = Interaction::new(
        "https://r.com/u/1",
        "https://e.com/p/1",
        InteractionType::Reply,
    );
    i.object_id = "https://r.com/s/1".into();
    i.mentioned_actors = vec!["https://blog.example.com/ap/actor".into()];
    storage.store_interaction(&i).unwrap();
    assert!(storage
        .get_interaction_by_object_id("https://r.com/s/1", InteractionStatus::Confirmed)
        .unwrap()
        .is_some());
    // exercise the interaction_mentions join (regression: renamed
    // `mentioned_actor_url` column).
    let mentioned = storage
        .get_interactions_mentioning(
            "https://blog.example.com/ap/actor",
            Some(InteractionType::Reply),
            InteractionStatus::Confirmed,
        )
        .unwrap();
    assert_eq!(mentioned.len(), 1);
    assert_eq!(mentioned[0].object_id, "https://r.com/s/1");
}

#[test]
fn test_document_cache() {
    let cache = DocumentCache::default();
    let calls = Arc::new(std::sync::atomic::AtomicUsize::new(0));
    let c2 = calls.clone();
    let v: Option<u32> = cache
        .get_or_render(
            vec!["a".into()],
            move || {
                c2.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
                Ok(Some(42u32))
            },
            None,
            None,
        )
        .unwrap();
    assert_eq!(v, Some(42));
    // Second call is a cache hit
    let c2 = calls.clone();
    let v: Option<u32> = cache
        .get_or_render(
            vec!["a".into()],
            move || {
                c2.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
                Ok(Some(7u32))
            },
            None,
            None,
        )
        .unwrap();
    assert_eq!(v, Some(42));
    assert_eq!(calls.load(std::sync::atomic::Ordering::SeqCst), 1);
}

#[test]
fn test_build_activities() {
    let like = build_like_activity(
        "https://a.com/ap/actor",
        "https://b.com/o/1",
        None,
        None,
        Some("https://a.com/a/1"),
        None,
        None,
    );
    assert_eq!(like["type"], "Like");
    assert_eq!(like["object"], "https://b.com/o/1");
    let follow = build_follow_activity(
        "https://a.com/ap/actor",
        "https://b.com/users/alice",
        None,
        None,
        Some("https://a.com/a/follow-1"),
        None,
        None,
    );
    assert_eq!(follow["type"], "Follow");
    assert_eq!(follow["object"], "https://b.com/users/alice");
    assert_eq!(follow["to"], json!(["https://b.com/users/alice"]));
    assert_eq!(follow["cc"], json!([]));
    // Mastodon-style relay subscription (FEP-ae0c): Public object, no
    // addressing.
    let relay_follow = build_follow_activity(
        "https://a.com/ap/actor",
        "https://www.w3.org/ns/activitystreams#Public",
        Some(vec![]),
        None,
        Some("https://a.com/a/follow-2"),
        None,
        None,
    );
    assert_eq!(
        relay_follow["object"],
        "https://www.w3.org/ns/activitystreams#Public"
    );
    assert_eq!(relay_follow["to"], json!([]));
    let del = build_delete_activity(
        "https://a.com/ap/actor",
        "https://a.com/o/9",
        None,
        None,
        None,
        None,
        None,
    );
    assert_eq!(del["object"]["type"], "Tombstone");
    assert_eq!(del["cc"][0], "https://a.com/ap/actor/followers");
    let undo_inner = json!({"id": "https://a.com/a/2", "type": "Like", "object": "x"});
    let undo = build_undo_activity(
        &undo_inner,
        "https://a.com/ap/actor",
        None,
        None,
        None,
        None,
        None,
    );
    assert_eq!(undo["type"], "Undo");
    let qa = build_quote_authorization(
        "https://a.com/ap/actor",
        "https://b.com/s/1",
        "https://a.com/o/1",
        None,
        None,
        None,
        None,
    );
    assert_eq!(qa["type"], "QuoteAuthorization");
    let followers = vec![Follower {
        actor_id: "a".into(),
        inbox: "https://r.com/u/1/inbox".into(),
        shared_inbox: "https://r.com/inbox".into(),
        followed_at: None,
        actor_data: Default::default(),
        target_actor_id: "".into(),
    }];
    assert_eq!(collect_inboxes(&followers), vec!["https://r.com/inbox"]);
}

#[test]
fn test_handler_actor_document_and_webfinger() {
    let dir = tempfile::tempdir().unwrap();
    let handler = make_handler(&dir);
    let doc = handler.get_actor_document();
    assert_eq!(doc["id"], "https://blog.example.com/ap/actor");
    assert_eq!(doc["preferredUsername"], "blog");
    assert!(doc["publicKey"]["publicKeyPem"]
        .as_str()
        .unwrap()
        .contains("PUBLIC KEY"));
    assert!(handler.is_valid_webfinger_resource(Some("acct:blog@blog.example.com")));
    assert!(handler.is_valid_webfinger_resource(Some("acct:@Blog@blog.example.com")));
    assert!(!handler.is_valid_webfinger_resource(Some("blog@blog.example.com")));
    assert!(!handler.is_valid_webfinger_resource(Some("acct:other@blog.example.com")));
    let wf = handler
        .get_webfinger_response(Some("acct:blog@blog.example.com"))
        .unwrap();
    assert_eq!(wf["subject"], "acct:blog@blog.example.com");
    assert!(handler
        .get_webfinger_response(Some("acct:other@blog.example.com"))
        .is_none());
    let ni = handler.get_nodeinfo_discovery();
    assert_eq!(
        ni["links"][0]["href"],
        "https://blog.example.com/nodeinfo/2.1"
    );
}

#[test]
fn test_actor_document_emits_config_tag() {
    let dir = tempfile::tempdir().unwrap();
    let mut cfg = make_config();
    cfg.tag = vec![
        json!({
            "type": "Hashtag",
            "name": "#rust",
            "href": "https://blog.example.com/tags/rust",
        }),
        json!({
            "type": "Emoji",
            "name": ":blobcat:",
            "icon": {"type": "Image", "mediaType": "image/png",
                     "url": "https://blog.example.com/emoji/blobcat.png"},
        }),
    ];
    let storage = Arc::new(FileActivityPubStorage::new(dir.path(), true).unwrap());
    let (priv_key, _) = generate_rsa_keypair(2048).unwrap();
    let h = ActivityPubHandler::new(storage, cfg, priv_key, HandlerOptions::default()).unwrap();
    let doc = h.get_actor_document();
    let tags = doc["tag"].as_array().unwrap();
    assert_eq!(tags.len(), 2);
    assert_eq!(tags[0]["type"], "Hashtag");
    assert_eq!(tags[1]["name"], ":blobcat:");
    // Round-trip: a parsed remote actor keeps its `tag` entries.
    let parsed = Actor::from_json(&doc);
    assert_eq!(parsed.tag.len(), 2);
}

#[test]
fn test_actor_document_omits_empty_tag() {
    let dir = tempfile::tempdir().unwrap();
    let handler = make_handler(&dir);
    let doc = handler.get_actor_document();
    assert!(doc.get("tag").is_none());
}

#[test]
fn test_dispatch_endpoints() {
    let dir = tempfile::tempdir().unwrap();
    let handler = make_handler(&dir);
    let opts = DispatchOptions::default();

    let req =
        |method: &str, path: &str, query: HashMap<String, String>, body: Vec<u8>| DispatchRequest {
            method: method.into(),
            path: path.into(),
            query,
            headers: HashMap::new(),
            body,
            remote_addr: "1.2.3.4".into(),
            request_target: None,
        };

    let resp = dispatch(
        &handler,
        &req("GET", "/ap/actor", HashMap::new(), vec![]),
        "/ap",
        &opts,
    );
    assert_eq!(resp.status, 200);
    let doc: Value = serde_json::from_slice(&resp.body).unwrap();
    assert_eq!(doc["preferredUsername"], "blog");

    let mut q = HashMap::new();
    q.insert("resource".into(), "acct:blog@blog.example.com".into());
    let resp = dispatch(
        &handler,
        &req("GET", "/.well-known/webfinger", q, vec![]),
        "/ap",
        &opts,
    );
    assert_eq!(resp.status, 200);
    let doc: Value = serde_json::from_slice(&resp.body).unwrap();
    assert_eq!(doc["subject"], "acct:blog@blog.example.com");

    // Bad JSON inbox body
    let resp = dispatch(
        &handler,
        &req("POST", "/ap/inbox", HashMap::new(), b"nope".to_vec()),
        "/ap",
        &opts,
    );
    assert_eq!(resp.status, 400);

    // Missing signature headers → 401
    let resp = dispatch(
        &handler,
        &req("POST", "/ap/inbox", HashMap::new(), b"{}".to_vec()),
        "/ap",
        &opts,
    );
    assert_eq!(resp.status, 401);

    // Followers collection
    let resp = dispatch(
        &handler,
        &req("GET", "/ap/followers", HashMap::new(), vec![]),
        "/ap",
        &opts,
    );
    assert_eq!(resp.status, 200);

    // Unknown path
    let resp = dispatch(
        &handler,
        &req("GET", "/nope", HashMap::new(), vec![]),
        "/ap",
        &opts,
    );
    assert_eq!(resp.status, 404);
}

#[test]
fn test_inbox_follow_skip_verification() {
    let dir = tempfile::tempdir().unwrap();
    let handler = make_handler(&dir);
    let follow = json!({
        "id": "https://r.com/f/1",
        "type": "Follow",
        "actor": "https://r.com/u/1",
        "object": "https://blog.example.com/ap/actor",
    });
    // Actor fetch fails (no network) → None result, no follower stored.
    let out = handler
        .process_inbox_activity(&follow, "POST", "/ap/inbox", None, None, true)
        .unwrap();
    assert!(out.is_none());
}

fn quote_request_handler(
    dir: &tempfile::TempDir,
) -> (Arc<ActivityPubHandler>, Arc<FileActivityPubStorage>) {
    let storage = Arc::new(FileActivityPubStorage::new(dir.path(), true).unwrap());
    let (priv_key, _) = generate_rsa_keypair(2048).unwrap();
    let opts = HandlerOptions {
        async_delivery: false,
        ..HandlerOptions::default()
    };
    let handler =
        Arc::new(ActivityPubHandler::new(storage.clone(), make_config(), priv_key, opts).unwrap());
    (handler, storage)
}

fn seed_quoting_actor(storage: &FileActivityPubStorage) {
    // ``.invalid`` guarantees the Accept delivery fails fast offline.
    storage
        .cache_remote_actor(
            "https://r.invalid/u/1",
            &json!({
                "id": "https://r.invalid/u/1",
                "type": "Person",
                "preferredUsername": "u1",
                "inbox": "https://r.invalid/u/1/inbox",
                "outbox": "https://r.invalid/u/1/outbox",
                "followers": "https://r.invalid/u/1/followers",
                "following": "https://r.invalid/u/1/following",
            }),
            None,
        )
        .unwrap();
}

#[test]
fn test_inbox_quote_request_local_object_approved() {
    let dir = tempfile::tempdir().unwrap();
    let (handler, storage) = quote_request_handler(&dir);
    seed_quoting_actor(&storage);

    let quote = json!({
        "id": "https://r.invalid/u/1/quote/1",
        "type": "QuoteRequest",
        "actor": "https://r.invalid/u/1",
        "object": "https://blog.example.com/post/1",
        "instrument": {
            "id": "https://r.invalid/u/1/status/1",
            "type": "Note",
            "attributedTo": "https://r.invalid/u/1",
            "quote": "https://blog.example.com/post/1",
        },
    });
    let out = handler
        .process_inbox_activity(&quote, "POST", "/ap/inbox", None, None, true)
        .unwrap();
    let accept = out.expect("a QuoteRequest for a local object is approved");
    assert_eq!(accept["type"], "Accept");
    assert_eq!(accept["actor"], "https://blog.example.com/ap/actor");

    let auth_id = accept["result"].as_str().unwrap();
    let stored = storage.get_quote_authorization(auth_id).unwrap().unwrap();
    assert_eq!(stored["type"], "QuoteAuthorization");
    assert_eq!(stored["attributedTo"], "https://blog.example.com/ap/actor");
    assert_eq!(
        stored["interactionTarget"],
        "https://blog.example.com/post/1"
    );
    assert_eq!(
        stored["interactingObject"],
        "https://r.invalid/u/1/status/1"
    );
}

#[test]
fn test_inbox_quote_request_remote_object_ignored() {
    let dir = tempfile::tempdir().unwrap();
    let (handler, storage) = quote_request_handler(&dir);
    seed_quoting_actor(&storage);

    // Quoting a remote object must not be approved: the authorization
    // would be attributed to this actor, which did not author the post.
    let quote = json!({
        "id": "https://r.invalid/u/1/quote/2",
        "type": "QuoteRequest",
        "actor": "https://r.invalid/u/1",
        "object": "https://elsewhere.invalid/post/1",
        "instrument": "https://r.invalid/u/1/status/2",
    });
    let out = handler
        .process_inbox_activity(&quote, "POST", "/ap/inbox", None, None, true)
        .unwrap();
    assert!(out.is_none());
    assert!(storage
        .get_quote_authorization("https://blog.example.com/ap/actor/quote_authorizations/x")
        .unwrap()
        .is_none());
}

#[test]
fn test_quote_authorization_revocation_stops_serving_it() {
    let dir = tempfile::tempdir().unwrap();
    let (handler, storage) = quote_request_handler(&dir);
    seed_quoting_actor(&storage);
    let quote = json!({
        "id": "https://r.invalid/u/1/quote/3",
        "type": "QuoteRequest",
        "actor": "https://r.invalid/u/1",
        "object": "https://blog.example.com/post/1",
        "instrument": {
            "id": "https://r.invalid/u/1/status/3",
            "type": "Note",
            "attributedTo": "https://r.invalid/u/1",
            "quote": "https://blog.example.com/post/1",
        },
    });
    let accept = handler
        .process_inbox_activity(&quote, "POST", "/ap/inbox", None, None, true)
        .unwrap()
        .expect("approved");
    let auth_id = accept["result"].as_str().unwrap().to_string();
    assert!(handler.get_quote_authorization(&auth_id).unwrap().is_some());

    assert!(handler
        .revoke_quote_authorization(&auth_id, "https://r.invalid/u/1", None)
        .unwrap());

    assert!(handler.get_quote_authorization(&auth_id).unwrap().is_none());
    // The retry path (a second call on the revoked stamp resends the
    // Delete) is covered by the custom-delivery-hook test below.
}

#[test]
fn test_quote_authorization_delete_round_trips_on_both_backends() {
    let file_dir = tempfile::tempdir().unwrap();
    let file = FileActivityPubStorage::new(file_dir.path(), true).unwrap();
    let sqlite = pubby_sdk::storage::db::SqliteActivityPubStorage::new(":memory:").unwrap();
    let auth_id = "https://blog.example.com/ap/actor/quote_authorizations/1";
    let backends: [&dyn pubby_sdk::storage::ActivityPubStorage; 2] = [&file, &sqlite];
    for storage in backends {
        storage
            .store_quote_authorization(auth_id, &json!({"id": auth_id}))
            .unwrap();
        assert!(storage.delete_quote_authorization(auth_id).unwrap());
        assert!(storage.get_quote_authorization(auth_id).unwrap().is_none());
        assert!(!storage.delete_quote_authorization(auth_id).unwrap());
    }
}

fn quote_request_for(quote_id: &str, status_id: &str) -> Value {
    json!({
        "id": format!("https://r.invalid/u/1/quote/{quote_id}"),
        "type": "QuoteRequest",
        "actor": "https://r.invalid/u/1",
        "object": "https://blog.example.com/post/1",
        "instrument": {
            "id": format!("https://r.invalid/u/1/status/{status_id}"),
            "type": "Note",
            "attributedTo": "https://r.invalid/u/1",
            "quote": "https://blog.example.com/post/1",
        },
    })
}

#[test]
fn test_quote_request_is_idempotent_and_revocation_sticks() {
    let dir = tempfile::tempdir().unwrap();
    let (handler, storage) = quote_request_handler(&dir);
    seed_quoting_actor(&storage);
    let quote = quote_request_for("a", "a");

    let first = handler
        .process_inbox_activity(&quote, "POST", "/ap/inbox", None, None, true)
        .unwrap()
        .expect("first request approved");
    let second = handler
        .process_inbox_activity(&quote, "POST", "/ap/inbox", None, None, true)
        .unwrap()
        .expect("redelivered request approved");
    let auth_id = first["result"].as_str().unwrap().to_string();
    assert_eq!(
        first["result"], second["result"],
        "a repeated request must resolve to the same stamp"
    );
    assert!(storage.get_quote_authorization(&auth_id).unwrap().is_some());

    assert!(handler
        .revoke_quote_authorization(&auth_id, "https://r.invalid/u/1", None)
        .unwrap());

    // The same request after the revocation is refused, not re-approved.
    let again = handler
        .process_inbox_activity(&quote, "POST", "/ap/inbox", None, None, true)
        .unwrap()
        .expect("a refused request is answered");
    assert_eq!(again["type"], "Reject");
    assert!(handler.get_quote_authorization(&auth_id).unwrap().is_none());

    // Clearing the revocation lets the author accept the quote again.
    assert!(storage.clear_quote_revoked(&auth_id).unwrap());
    let cleared = handler
        .process_inbox_activity(&quote, "POST", "/ap/inbox", None, None, true)
        .unwrap()
        .expect("re-approved after the revocation was cleared");
    assert_eq!(cleared["type"], "Accept");
    assert_eq!(cleared["result"], json!(auth_id));
}

#[test]
fn test_redelivery_racing_a_revocation_is_rejected() {
    // A QuoteRequest that races the author's revocation must not
    // resurrect the quote (review-05 W3): the approval path re-checks
    // the revocation after storing.
    let dir = tempfile::tempdir().unwrap();
    let storage = Arc::new(FileActivityPubStorage::new(dir.path(), true).unwrap());
    seed_quoting_actor(&storage);
    let (priv_key, _) = generate_rsa_keypair(2048).unwrap();
    let handler_slot: Arc<std::sync::Mutex<Option<Arc<ActivityPubHandler>>>> =
        Arc::new(std::sync::Mutex::new(None));
    let slot = handler_slot.clone();
    let opts = HandlerOptions {
        async_delivery: false,
        // No network in tests: the mid-callback revocation's Delete goes
        // to this no-op hook instead of a blocking fan-out.
        deliver: Some(Arc::new(|_inbox_url: &str, _activity: &Value| {})),
        // The handler is filled into the slot after construction; the
        // callback runs during process, so it is always set by then.
        quote_policy: Some(Arc::new(
            move |quoted: &str, quoting: &str, _requester: &str| {
                if let Some(handler) = slot.lock().unwrap().as_ref() {
                    let auth_id = quote_authorization_id(&handler.actor_id, quoting, quoted);
                    let _ =
                        handler.revoke_quote_authorization(&auth_id, "https://r.invalid/u/1", None);
                }
                Some(pubby_sdk::handlers::QuotePolicyDecision::Approve)
            },
        )),
        ..HandlerOptions::default()
    };
    let handler =
        Arc::new(ActivityPubHandler::new(storage.clone(), make_config(), priv_key, opts).unwrap());
    *handler_slot.lock().unwrap() = Some(handler.clone());

    let quote = quote_request_for("c", "c");
    let accept = handler
        .process_inbox_activity(&quote, "POST", "/ap/inbox", None, None, true)
        .unwrap()
        .expect("first request approved");
    let auth_id = accept["result"].as_str().unwrap().to_string();

    // The second delivery revokes from inside the policy callback and
    // then approves — the re-check must answer Reject instead.
    let racing = handler
        .process_inbox_activity(&quote, "POST", "/ap/inbox", None, None, true)
        .unwrap()
        .expect("racing request is answered");
    assert_eq!(racing["type"], "Reject");
    assert!(handler.get_quote_authorization(&auth_id).unwrap().is_none());
    assert!(storage.is_quote_revoked(&auth_id).unwrap());
}

#[test]
fn test_concurrent_store_and_revocation_never_resurrects() {
    // The file adapter's tombstone guard must be atomic: a store that
    // races a revocation must not overwrite the marker the revocation
    // wrote (review-06 W1). `store_quote_authorization` holds the path
    // lock across its check and its write, so whichever operation runs
    // last leaves the tombstone in place.
    for _ in 0..64 {
        let dir = tempfile::tempdir().unwrap();
        let storage = Arc::new(FileActivityPubStorage::new(dir.path(), true).unwrap());
        let auth_id = "https://blog.example.com/ap/actor/quote_authorizations/race";
        storage
            .store_quote_authorization(auth_id, &json!({"id": auth_id}))
            .unwrap();

        let barrier = Arc::new(std::sync::Barrier::new(2));
        let store_storage = storage.clone();
        let store_barrier = barrier.clone();
        let store_auth = auth_id.to_string();
        let store = std::thread::spawn(move || {
            store_barrier.wait();
            store_storage
                .store_quote_authorization(&store_auth, &json!({"id": store_auth}))
                .unwrap();
        });
        let mark_barrier = barrier.clone();
        let mark_storage = storage.clone();
        let mark = std::thread::spawn(move || {
            mark_barrier.wait();
            mark_storage.mark_quote_revoked(auth_id).unwrap()
        });

        store.join().unwrap();
        assert!(mark.join().unwrap());
        assert!(
            storage.is_quote_revoked(auth_id).unwrap(),
            "a store racing a revocation must not overwrite the tombstone"
        );
    }
}

#[test]
fn test_storing_does_not_resurrect_a_revoked_authorization() {
    // A redelivered approval must not overwrite the tombstone
    // (review-05 W3): the file adapter refuses the write, SQL keeps the
    // stamp hidden behind the marker.
    let file_dir = tempfile::tempdir().unwrap();
    let file = FileActivityPubStorage::new(file_dir.path(), true).unwrap();
    let sqlite = pubby_sdk::storage::db::SqliteActivityPubStorage::new(":memory:").unwrap();
    let auth_id = "https://blog.example.com/ap/actor/quote_authorizations/1";
    let backends: [&dyn pubby_sdk::storage::ActivityPubStorage; 2] = [&file, &sqlite];
    for storage in backends {
        storage
            .store_quote_authorization(auth_id, &json!({"id": auth_id}))
            .unwrap();
        assert!(storage.mark_quote_revoked(auth_id).unwrap());

        storage
            .store_quote_authorization(auth_id, &json!({"id": auth_id}))
            .unwrap();

        assert!(storage.is_quote_revoked(auth_id).unwrap());
        assert!(storage.get_quote_authorization(auth_id).unwrap().is_none());
    }
}

#[test]
fn test_quote_revocation_goes_through_the_custom_delivery_hook() {
    let dir = tempfile::tempdir().unwrap();
    let storage = Arc::new(FileActivityPubStorage::new(dir.path(), true).unwrap());
    seed_quoting_actor(&storage);
    let delivered: Arc<std::sync::Mutex<Vec<Value>>> = Arc::new(std::sync::Mutex::new(Vec::new()));
    let sink = delivered.clone();
    let (priv_key, _) = generate_rsa_keypair(2048).unwrap();
    let opts = HandlerOptions {
        async_delivery: false,
        deliver: Some(Arc::new(move |inbox_url: &str, activity: &Value| {
            sink.lock().unwrap().push(json!({
                "inbox": inbox_url,
                "type": activity["type"],
                "object": activity["object"],
                "to": activity["to"],
            }));
        })),
        ..HandlerOptions::default()
    };
    let handler =
        Arc::new(ActivityPubHandler::new(storage.clone(), make_config(), priv_key, opts).unwrap());

    let quote = quote_request_for("b", "b");
    let accept = handler
        .process_inbox_activity(&quote, "POST", "/ap/inbox", None, None, true)
        .unwrap()
        .expect("approved");
    let auth_id = accept["result"].as_str().unwrap().to_string();
    delivered.lock().unwrap().clear();

    assert!(handler
        .revoke_quote_authorization(&auth_id, "https://r.invalid/u/1", None)
        .unwrap());

    let deliveries = delivered.lock().unwrap();
    assert_eq!(
        deliveries.len(),
        1,
        "the revocation must use the custom delivery hook, not a built-in POST"
    );
    assert_eq!(deliveries[0]["type"], "Delete");
    assert_eq!(deliveries[0]["object"], json!(auth_id));
    assert_eq!(deliveries[0]["to"], json!(["https://r.invalid/u/1"]));
    drop(deliveries);

    // A failed delivery can be retried: the second call sends it again.
    assert!(handler
        .revoke_quote_authorization(&auth_id, "https://r.invalid/u/1", None)
        .unwrap());
    let deliveries = delivered.lock().unwrap();
    assert_eq!(deliveries.len(), 2, "the retry resends the Delete");
    assert_eq!(deliveries[1]["object"], json!(auth_id));
}

#[test]
fn test_quote_revocation_addresses_the_extra_recipients() {
    let dir = tempfile::tempdir().unwrap();
    let storage = Arc::new(FileActivityPubStorage::new(dir.path(), true).unwrap());
    seed_quoting_actor(&storage);
    storage
        .cache_remote_actor(
            "https://other.example/ap/actor",
            &json!({
                "id": "https://other.example/ap/actor",
                "inbox": "https://other.example/ap/inbox",
            }),
            None,
        )
        .unwrap();
    let delivered: Arc<std::sync::Mutex<Vec<Value>>> = Arc::new(std::sync::Mutex::new(Vec::new()));
    let sink = delivered.clone();
    let (priv_key, _) = generate_rsa_keypair(2048).unwrap();
    let opts = HandlerOptions {
        async_delivery: false,
        deliver: Some(Arc::new(move |_inbox: &str, activity: &Value| {
            sink.lock().unwrap().push(json!(activity));
        })),
        ..HandlerOptions::default()
    };
    let handler =
        Arc::new(ActivityPubHandler::new(storage.clone(), make_config(), priv_key, opts).unwrap());

    let quote = quote_request_for("c", "c");
    let accept = handler
        .process_inbox_activity(&quote, "POST", "/ap/inbox", None, None, true)
        .unwrap()
        .expect("approved");
    let auth_id = accept["result"].as_str().unwrap().to_string();
    delivered.lock().unwrap().clear();

    handler
        .revoke_quote_authorization(
            &auth_id,
            "https://r.invalid/u/1",
            Some(&["https://other.example/ap/actor".to_string()]),
        )
        .unwrap();

    let deliveries = delivered.lock().unwrap();
    assert_eq!(deliveries.len(), 2, "hook called once per addressed inbox");
    let delete = deliveries
        .iter()
        .find(|d| d["type"] == "Delete")
        .expect("the revocation Delete");
    assert_eq!(
        delete["to"],
        json!(["https://r.invalid/u/1", "https://other.example/ap/actor"])
    );
}

#[test]
fn test_quote_revocation_refuses_a_foreign_stamp() {
    let dir = tempfile::tempdir().unwrap();
    let (handler, storage) = quote_request_handler(&dir);
    let auth_id = "https://blog.example.com/ap/actor/quote_authorizations/foreign";
    storage
        .store_quote_authorization(
            auth_id,
            &json!({
                "id": auth_id,
                "type": "QuoteAuthorization",
                "attributedTo": "https://elsewhere.example/ap/actor",
            }),
        )
        .unwrap();

    let result = handler.revoke_quote_authorization(auth_id, "https://r.invalid/u/1", None);
    assert!(result.is_err(), "another actor's stamp must not be revoked");
    assert!(storage.get_quote_authorization(auth_id).unwrap().is_some());
}

#[test]
fn test_quote_revocation_drops_the_cached_document() {
    let dir = tempfile::tempdir().unwrap();
    let storage = Arc::new(FileActivityPubStorage::new(dir.path(), true).unwrap());
    seed_quoting_actor(&storage);
    let cache = Arc::new(pubby_sdk::cache::DocumentCache::new(
        None, 1024, 3600.0, 300.0, 2.0, None,
    ));
    let (priv_key, _) = generate_rsa_keypair(2048).unwrap();
    let opts = HandlerOptions {
        async_delivery: false,
        document_cache: Some(cache.clone()),
        ..HandlerOptions::default()
    };
    let handler =
        Arc::new(ActivityPubHandler::new(storage.clone(), make_config(), priv_key, opts).unwrap());

    let quote = quote_request_for("d", "d");
    let accept = handler
        .process_inbox_activity(&quote, "POST", "/ap/inbox", None, None, true)
        .unwrap()
        .expect("approved");
    let auth_id = accept["result"].as_str().unwrap().to_string();

    let key = pubby_sdk::cache::quote_authorization_key(&auth_id);
    let cached = cache
        .get_or_render::<Value, _>(key.clone(), || Ok(Some(json!({"id": auth_id}))), None, None)
        .unwrap();
    assert!(cached.is_some(), "the document is cached after a read");

    handler
        .revoke_quote_authorization(&auth_id, "https://r.invalid/u/1", None)
        .unwrap();

    let fetched = Arc::new(std::sync::atomic::AtomicBool::new(false));
    let flag = fetched.clone();
    let after = cache
        .get_or_render::<Value, _>(
            key,
            move || {
                flag.store(true, std::sync::atomic::Ordering::SeqCst);
                Ok(None)
            },
            None,
            None,
        )
        .unwrap();
    assert!(after.is_none());
    assert!(
        fetched.load(std::sync::atomic::Ordering::SeqCst),
        "the cached stamp must be dropped on revocation"
    );
}

#[test]
fn test_quote_revocation_delete_covers_the_legacy_table() {
    let db_path = tempfile::NamedTempFile::new().unwrap().path().to_path_buf();
    {
        let conn = rusqlite::Connection::open(&db_path).unwrap();
        conn.execute(
            "CREATE TABLE quote_authorizations (
                authorization_id TEXT PRIMARY KEY,
                authorization_data TEXT NOT NULL,
                created_at TEXT NOT NULL
            )",
            [],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO quote_authorizations (authorization_id, authorization_data, created_at)
             VALUES ('https://blog.example.com/ap/actor/quote_authorizations/legacy', '{}', 'now')",
            [],
        )
        .unwrap();
    }
    let storage =
        pubby_sdk::storage::db::SqliteActivityPubStorage::new(db_path.to_str().unwrap()).unwrap();
    let legacy_id = "https://blog.example.com/ap/actor/quote_authorizations/legacy";
    assert!(storage
        .get_quote_authorization(legacy_id)
        .unwrap()
        .is_some());
    assert!(storage.delete_quote_authorization(legacy_id).unwrap());
    assert!(storage
        .get_quote_authorization(legacy_id)
        .unwrap()
        .is_none());
}

#[test]
fn test_quote_revocation_covers_a_legacy_only_stamp() {
    // A stamp living only in the legacy table is served by
    // `get_quote_authorization`, so it must be revocable too
    // (review-05 W2): before the fix, `mark_quote_revoked` returned
    // `Ok(false)` and left the stamp served.
    let db_path = tempfile::NamedTempFile::new().unwrap().path().to_path_buf();
    {
        let conn = rusqlite::Connection::open(&db_path).unwrap();
        conn.execute(
            "CREATE TABLE quote_authorizations (
                authorization_id TEXT PRIMARY KEY,
                authorization_data TEXT NOT NULL,
                created_at TEXT NOT NULL
            )",
            [],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO quote_authorizations (authorization_id, authorization_data, created_at)
             VALUES ('https://blog.example.com/ap/actor/quote_authorizations/legacy', '{}', 'now')",
            [],
        )
        .unwrap();
    }
    let storage =
        pubby_sdk::storage::db::SqliteActivityPubStorage::new(db_path.to_str().unwrap()).unwrap();
    let legacy_id = "https://blog.example.com/ap/actor/quote_authorizations/legacy";
    assert!(storage
        .get_quote_authorization(legacy_id)
        .unwrap()
        .is_some());

    assert!(storage.mark_quote_revoked(legacy_id).unwrap());
    assert!(storage.is_quote_revoked(legacy_id).unwrap());
    assert!(storage
        .get_quote_authorization(legacy_id)
        .unwrap()
        .is_none());
}

#[test]
fn test_quote_revocation_round_trips_on_both_backends() {
    let file_dir = tempfile::tempdir().unwrap();
    let file = FileActivityPubStorage::new(file_dir.path(), true).unwrap();
    let sqlite = pubby_sdk::storage::db::SqliteActivityPubStorage::new(":memory:").unwrap();
    let auth_id = "https://blog.example.com/ap/actor/quote_authorizations/1";
    let backends: [&dyn pubby_sdk::storage::ActivityPubStorage; 2] = [&file, &sqlite];
    for storage in backends {
        assert!(!storage.mark_quote_revoked(auth_id).unwrap());
        storage
            .store_quote_authorization(auth_id, &json!({"id": auth_id}))
            .unwrap();
        assert!(storage.mark_quote_revoked(auth_id).unwrap());
        assert!(storage.is_quote_revoked(auth_id).unwrap());
        assert!(
            storage.get_quote_authorization(auth_id).unwrap().is_none(),
            "a revoked stamp is served as not found"
        );
        // Idempotent: marking an already-revoked stamp stays revoked.
        assert!(storage.mark_quote_revoked(auth_id).unwrap());
        assert!(storage.clear_quote_revoked(auth_id).unwrap());
        assert!(!storage.is_quote_revoked(auth_id).unwrap());
        assert!(!storage.clear_quote_revoked(auth_id).unwrap());
    }
}

#[test]
fn test_quote_revocation_marker_write_is_atomic_with_the_delete() {
    // A failed marker write must not leave the authorization deleted but
    // the revocation unrecorded (review-04 W6). Only the marker insert
    // fails — via a trigger — so the delete is staged in the same
    // transaction and must roll back with it (review-05 W4).
    let db_path = tempfile::NamedTempFile::new().unwrap().path().to_path_buf();
    let storage =
        pubby_sdk::storage::db::SqliteActivityPubStorage::new(db_path.to_str().unwrap()).unwrap();
    let auth_id = "https://blog.example.com/ap/actor/quote_authorizations/1";
    storage
        .store_quote_authorization(auth_id, &json!({"id": auth_id}))
        .unwrap();

    // Fail only the marker insert, not the surrounding statements.
    rusqlite::Connection::open(&db_path)
        .unwrap()
        .execute(
            "CREATE TRIGGER fail_marker_insert BEFORE INSERT ON quote_revocations
             BEGIN SELECT RAISE(ABORT, 'disk full'); END",
            [],
        )
        .unwrap();

    assert!(storage.mark_quote_revoked(auth_id).is_err());

    assert!(
        storage.get_quote_authorization(auth_id).unwrap().is_some(),
        "the delete must roll back with the failed marker write"
    );
    assert!(!storage.is_quote_revoked(auth_id).unwrap());
}

#[test]
fn test_outbox_publish_and_collection() {
    let dir = tempfile::tempdir().unwrap();
    let handler = make_handler(&dir);
    let mut obj = Object::new("https://blog.example.com/posts/1");
    obj.content = "Hello".into();
    obj.attributed_to = json!(handler.actor_id);
    obj.to = vec![AS_PUBLIC.to_string()];
    obj.cc = vec![handler.followers_url.clone()];
    let activity = handler.publish_object(&obj, None).unwrap();
    assert_eq!(activity["type"], "Create");
    let outbox = handler.get_outbox(None, None).unwrap();
    assert_eq!(outbox["totalItems"], 1);
}

#[test]
fn test_mastodon_api() {
    let dir = tempfile::tempdir().unwrap();
    let handler = make_handler(&dir);
    let api = pubby_sdk::server::mastodon::MastodonAPI::new(handler);
    let (body, status) = api.instance_v1();
    assert_eq!(status, 200);
    assert_eq!(body["uri"], "blog.example.com");
    let (body, status) = api.accounts_lookup(Some("blog@blog.example.com"));
    assert_eq!(status, 200);
    assert_eq!(body["username"], "blog");
    let (_, status) = api.accounts_lookup(Some("nope@elsewhere.com"));
    assert_eq!(status, 404);
    let (body, status) = api.accounts_get("1");
    assert_eq!(status, 200);
    assert_eq!(body["acct"], "blog@blog.example.com");
}

#[test]
fn test_renderer() {
    let mut i = Interaction::new(
        "https://r.com/users/alice",
        "https://blog.example.com/posts/1",
        InteractionType::Reply,
    );
    i.content = "<p>Nice post!</p><script>alert(1)</script>".into();
    i.author_name = "Alice".into();
    i.author_url = "https://r.com/users/alice".into();
    let renderer = pubby_sdk::render::InteractionsRenderer::new();
    let html = renderer.render_interaction(&i, None);
    assert!(html.contains("ap-interaction-reply"));
    assert!(html.contains("<p>Nice post!</p>"));
    assert!(!html.contains("script"));
    let list = renderer.render_interactions(&[i], None);
    assert!(list.contains("ap-interactions"));
}

// ---------- Review regression tests ----------

#[test]
fn test_handler_options_defaults_match_python() {
    let o = HandlerOptions::default();
    assert_eq!(o.http_timeout, 15.0);
    assert_eq!(o.max_retries, 3);
    assert_eq!(o.max_delivery_workers, 10);
    assert!(o.auto_approve_quotes);
    assert!(o.async_delivery);
    assert!(!o.store_local_only);
    assert_eq!(o.software_name, "pubby");
    assert!(!o.strict_attribution);
}

#[test]
fn test_safe_url_xss() {
    use pubby_sdk::render::template_utils::safe_url;
    assert_eq!(safe_url("https://e.com/x"), "https://e.com/x");
    assert_eq!(safe_url("javascript:alert(1)"), "");
    assert_eq!(safe_url("javascript&#58;alert(1)"), "");
    assert_eq!(safe_url("https://e.com/\" onclick=\"x"), "");
    assert_eq!(safe_url("https://e.com/<script>"), "");
    assert_eq!(safe_url("//evil.com/x"), "");
    assert_eq!(safe_url("data:text/html,<script>"), "");
}

#[test]
fn test_sanitize_html_href_xss() {
    use pubby_sdk::render::sanitize_html;
    // Entity-encoded scheme smuggling is rejected.
    let out = sanitize_html(r#"<a href="jav&#x61;script:alert(1)">x</a>"#);
    assert!(!out.contains("jav"), "got: {out}");
    let out = sanitize_html(r#"<a href="&#106;&#97;vascript:alert(1)">x</a>"#);
    assert!(!out.contains("href"), "got: {out}");
    let out = sanitize_html(r#"<a href="//evil.example.com">x</a>"#);
    assert!(!out.contains("href"), "got: {out}");
    // Event-handler attributes are still stripped.
    let out = sanitize_html(r#"<a href="https://e.com" onclick="alert(1)">x</a>"#);
    assert!(!out.contains("onclick"), "got: {out}");
    // Legitimate links survive.
    let out = sanitize_html(r#"<a href="https://e.com/p">x</a>"#);
    assert!(out.contains(r#"href="https://e.com/p""#), "got: {out}");
    let out = sanitize_html(r#"<a href="/relative">x</a>"#);
    assert!(out.contains(r#"href="/relative""#), "got: {out}");
}

#[test]
fn test_custom_template_autoescape() {
    let mut i = Interaction::new(
        "https://r.com/u/a",
        "https://blog.example.com/ap/actor",
        InteractionType::Mention,
    );
    i.author_name = "<img src=x onerror=alert(1)>".into();
    let renderer = pubby_sdk::render::InteractionsRenderer::new();
    let html = renderer.render_interaction(&i, Some("{{ interaction.author_name }}"));
    assert!(!html.contains("<img"), "got: {html}");
    assert!(html.contains("&lt;img"), "got: {html}");
    // safe_url output is auto-escaped inside attributes too.
    let mut i2 = i.clone();
    i2.author_url = "javascript:alert(1)".into();
    let html2 = renderer.render_interaction(
        &i2,
        Some(r#"<a href="{{ safe_url(interaction.author_url) }}">x</a>"#),
    );
    assert!(!html2.contains("javascript"), "got: {html2}");
}

#[test]
fn test_interaction_from_json_strict() {
    let data = json!({
        "source_actor_id": "a",
        "target_resource": "t",
        "interaction_type": "unknown-type",
        "status": "confirmed",
    });
    assert!(Interaction::from_json(&data).is_err());
    let data = json!({
        "source_actor_id": "a",
        "target_resource": "t",
        "interaction_type": "like",
        "status": "bogus",
    });
    assert!(Interaction::from_json(&data).is_err());
    let data = json!({
        "source_actor_id": "a",
        "target_resource": "t",
        "interaction_type": "like",
        "status": "confirmed",
    });
    assert!(Interaction::from_json(&data).is_ok());
}

#[test]
fn test_activity_embedded_actor() {
    let a = Activity::from_json(&json!({
        "type": "Delete",
        "actor": {"id": "https://r.com/users/alice", "type": "Person"},
        "object": "https://r.com/posts/1",
    }));
    assert_eq!(a.actor, "https://r.com/users/alice");
}

#[test]
fn test_attribution_scalar_bypass() {
    // Non-empty non-string/list/dict attributedTo must not slide.
    for v in [json!(false), json!(0), json!(0.0), json!(true), json!(1)] {
        let obj = json!({"attributedTo": v, "id": "https://a.com/o/1"});
        assert!(
            pubby_sdk::attribution::validate("https://a.com/u/1", &obj).is_err(),
            "attributedTo={v} should fail"
        );
    }
    // String match passes; mismatch fails.
    let obj = json!({"attributedTo": "https://a.com/u/1"});
    assert!(pubby_sdk::attribution::validate("https://a.com/u/1", &obj).is_ok());
    let obj = json!({"attributedTo": "https://evil.com/u/2"});
    assert!(pubby_sdk::attribution::validate("https://a.com/u/1", &obj).is_err());
    // Array containing the actor (as object) passes.
    let obj = json!({"attributedTo": [{"id": "https://a.com/u/1"}]});
    assert!(pubby_sdk::attribution::validate("https://a.com/u/1", &obj).is_ok());
}

#[test]
fn test_ssrf_outbound_url() {
    use pubby_sdk::http::is_safe_outbound_url;
    assert!(is_safe_outbound_url("https://example.com/ap/actor"));
    assert!(is_safe_outbound_url("https://mastodon.social/users/a"));
    for bad in [
        "http://localhost/x",
        "https://127.0.0.1/x",
        "http://169.254.169.254/latest/meta-data",
        "https://10.0.0.1/x",
        "https://192.168.1.1/x",
        "https://[::1]/x",
        "https://[fe80::1]/x",
        "https://metadata.google.internal/x",
        "https://printer.local/x",
        "ftp://example.com/x",
        "file:///etc/passwd",
        "not-a-url",
    ] {
        assert!(!is_safe_outbound_url(bad), "{bad} should be unsafe");
    }
}

#[test]
fn test_signature_digest_required() {
    let (priv_key, pub_key) = generate_rsa_keypair(2048).unwrap();
    let body = br#"{"type":"Follow"}"#;
    let url = "https://blog.example.com/ap/inbox";
    let key_id = "https://r.com/u/1#main-key";

    let no_digest = [
        "(request-target)".to_string(),
        "host".to_string(),
        "date".to_string(),
    ];
    fn opts<'a>(hdrs: &'a [String]) -> pubby_sdk::crypto::signatures::SignOptions<'a> {
        pubby_sdk::crypto::signatures::SignOptions {
            headers: HashMap::new(),
            signed_headers: Some(hdrs),
        }
    }

    // 1. Digest header entirely missing → reject.
    let headers = sign_request(
        &priv_key,
        key_id,
        "POST",
        url,
        Some(body),
        &opts(&no_digest),
    )
    .unwrap();
    assert!(verify_request(&pub_key, "POST", "/ap/inbox", &headers, Some(body)).is_err());

    // 2. Digest header present but not signed → reject.
    let mut headers = sign_request(
        &priv_key,
        key_id,
        "POST",
        url,
        Some(body),
        &opts(&no_digest),
    )
    .unwrap();
    headers.insert(
        "Digest".to_string(),
        pubby_sdk::crypto::signatures::build_digest(body),
    );
    assert!(verify_request(&pub_key, "POST", "/ap/inbox", &headers, Some(body)).is_err());

    // 3. Properly signed digest → ok.
    let all = [
        "(request-target)".to_string(),
        "host".to_string(),
        "date".to_string(),
        "digest".to_string(),
    ];
    let headers = sign_request(&priv_key, key_id, "POST", url, Some(body), &opts(&all)).unwrap();
    assert!(verify_request(&pub_key, "POST", "/ap/inbox", &headers, Some(body)).unwrap());
}

#[test]
fn test_signature_date_freshness() {
    let (priv_key, pub_key) = generate_rsa_keypair(2048).unwrap();
    let url = "https://blog.example.com/ap/inbox";
    let key_id = "https://r.com/u/1#main-key";
    let signed = [
        "(request-target)".to_string(),
        "host".to_string(),
        "date".to_string(),
    ];

    // Stale signed Date (over the 300s skew bound) → reject.
    let old = chrono::Utc::now() - chrono::Duration::hours(2);
    let mut custom = HashMap::new();
    custom.insert(
        "Date".to_string(),
        old.format("%a, %d %b %Y %H:%M:%S GMT").to_string(),
    );
    let headers = sign_request(
        &priv_key,
        key_id,
        "POST",
        url,
        None,
        &pubby_sdk::crypto::signatures::SignOptions {
            headers: custom,
            signed_headers: Some(&signed),
        },
    )
    .unwrap();
    assert!(verify_request(&pub_key, "POST", "/ap/inbox", &headers, None).is_err());

    // Fresh signed Date → ok.
    let headers = sign_request(
        &priv_key,
        key_id,
        "POST",
        url,
        None,
        &pubby_sdk::crypto::signatures::SignOptions {
            headers: HashMap::new(),
            signed_headers: Some(&signed),
        },
    )
    .unwrap();
    assert!(verify_request(&pub_key, "POST", "/ap/inbox", &headers, None).unwrap());
}

#[test]
fn test_parse_dt_negative_fraction() {
    let dt = pubby_sdk::model::parse_dt(&json!(-0.5)).unwrap();
    assert_eq!(
        pubby_sdk::model::dt_to_iso(&dt),
        "1969-12-31T23:59:59.500000+00:00"
    );
    let dt = pubby_sdk::model::parse_dt(&json!(-1.5)).unwrap();
    assert_eq!(
        pubby_sdk::model::dt_to_iso(&dt),
        "1969-12-31T23:59:58.500000+00:00"
    );
}

#[test]
fn test_normalize_domain() {
    use pubby_sdk::moderation::normalize_domain;
    assert_eq!(normalize_domain("https://[::1]:8080/x"), "::1");
    assert_eq!(normalize_domain("https://EXAMPLE.com/u"), "example.com");
    assert_eq!(
        normalize_domain("https://xn--e1afmkfd.xn--p1ai/u"),
        "пример.рф"
    );
}

#[test]
fn test_cache_single_flight() {
    use std::sync::atomic::{AtomicUsize, Ordering};
    let cache = Arc::new(pubby_sdk::cache::DocumentCache::default());
    let renders = Arc::new(AtomicUsize::new(0));
    let mut handles = Vec::new();
    for _ in 0..16 {
        let cache = cache.clone();
        let renders = renders.clone();
        handles.push(std::thread::spawn(move || {
            let key = vec!["k".to_string()];
            cache.get_or_render(
                key,
                || {
                    renders.fetch_add(1, Ordering::SeqCst);
                    std::thread::sleep(std::time::Duration::from_millis(30));
                    Ok(Some(json!({"v": 42})))
                },
                None,
                None,
            )
        }));
    }
    let results: Vec<_> = handles.into_iter().map(|h| h.join().unwrap()).collect();
    for r in results {
        assert_eq!(r.unwrap(), Some(json!({"v": 42})));
    }
    assert_eq!(renders.load(Ordering::SeqCst), 1);
}

#[test]
fn test_cache_invalidation_race() {
    let cache = pubby_sdk::cache::DocumentCache::default();
    let key = vec!["inv".to_string()];
    cache
        .get_or_render(key.clone(), || Ok(Some(json!({"v": 1}))), None, None)
        .unwrap();
    cache.invalidate_prefix(&[vec!["inv".to_string()]]);
    // After invalidation a second render must run (stale result dropped).
    let out = cache
        .get_or_render(key, || Ok(Some(json!({"v": 2}))), None, None)
        .unwrap();
    assert_eq!(out, Some(json!({"v": 2})));
}

#[test]
fn test_async_single_flight() {
    use std::sync::atomic::{AtomicUsize, Ordering};
    let cache = Arc::new(pubby_sdk::cache::DocumentCache::default());
    let renders = Arc::new(AtomicUsize::new(0));
    futures::executor::block_on(async {
        let key = vec!["async".to_string()];
        let c1 = cache.clone();
        let k1 = key.clone();
        let r1 = renders.clone();
        let f1 = c1.get_or_render_async::<serde_json::Value, _, _>(
            k1,
            move || async move {
                r1.fetch_add(1, Ordering::SeqCst);
                futures_timer::Delay::new(std::time::Duration::from_millis(20)).await;
                Ok(Some(json!({"a": 1})))
            },
            None,
            None,
        );
        let c2 = cache.clone();
        let f2 = c2.get_or_render_async::<serde_json::Value, _, _>(
            key,
            || async { Ok(None) },
            None,
            None,
        );
        let (o1, o2) = futures::join!(f1, f2);
        assert_eq!(o1.unwrap(), Some(json!({"a": 1})));
        // Waiter sees the owner's result, not its own None.
        assert_eq!(o2.unwrap(), Some(json!({"a": 1})));
    });
    assert_eq!(renders.load(Ordering::SeqCst), 1);
}

#[test]
fn test_mention_target_is_actor() {
    let dir = tempfile::tempdir().unwrap();
    let handler = make_handler(&dir);
    let actor_id = handler.actor_id.clone();
    let activity = json!({
        "id": "https://r.com/acts/1",
        "type": "Create",
        "actor": "https://r.com/users/alice",
        "to": [AS_PUBLIC],
        "object": {
            "id": "https://r.com/posts/1",
            "type": "Note",
            "content": "hello @blog",
            "to": [AS_PUBLIC],
            "tag": [{"type": "Mention", "href": actor_id}],
        },
    });
    handler
        .process_inbox_activity(&activity, "POST", "/ap/inbox", None, None, true)
        .unwrap();
    let interactions = handler
        .storage
        .get_interactions(
            &actor_id,
            Some(InteractionType::Mention),
            InteractionStatus::Confirmed,
        )
        .unwrap();
    assert_eq!(interactions.len(), 1);
    assert_eq!(interactions[0].target_resource, actor_id);
}

#[test]
fn test_follow_happy_path() {
    let dir = tempfile::tempdir().unwrap();
    let handler = make_handler(&dir);
    let actor_id = handler.actor_id.clone();
    // Seed the remote actor's cached document so no network is needed.
    handler
        .storage
        .cache_remote_actor(
            "https://r.com/users/alice",
            &json!({
                "id": "https://r.com/users/alice",
                "type": "Person",
                "preferredUsername": "alice",
                "inbox": "https://r.com/users/alice/inbox",
            }),
            None,
        )
        .unwrap();
    let activity = json!({
        "id": "https://r.com/acts/f1",
        "type": "Follow",
        "actor": "https://r.com/users/alice",
        "object": actor_id,
    });
    handler
        .process_inbox_activity(&activity, "POST", "/ap/inbox", None, None, true)
        .unwrap();
    let followers = handler.storage.get_followers(Some(&actor_id)).unwrap();
    assert_eq!(followers.len(), 1);
    assert_eq!(followers[0].actor_id, "https://r.com/users/alice");
}

#[test]
fn test_accept_reject_follow_request() {
    let dir = tempfile::tempdir().unwrap();
    let handler = make_handler(&dir);
    handler
        .storage
        .cache_remote_actor(
            "https://r.com/users/bob",
            &json!({
                "id": "https://r.com/users/bob",
                "inbox": "https://r.com/users/bob/inbox",
            }),
            None,
        )
        .unwrap();
    let options = pubby_sdk::follows::FollowResponseOptions {
        deliver: Some(Arc::new(|_: &str, _: &Value| {})),
        ..Default::default()
    };
    let request = |actor: &str| FollowRequest {
        actor_id: actor.into(),
        target_actor_id: handler.actor_id.clone(),
        inbox: format!("{actor}/inbox"),
        shared_inbox: String::new(),
        actor_data: serde_json::Map::new(),
        activity: json!({"type": "Follow", "actor": actor, "object": handler.actor_id})
            .as_object()
            .unwrap()
            .clone(),
        requested_at: Some(chrono::Utc::now()),
    };
    let bob = request("https://r.com/users/bob");
    handler.storage.store_follow_request(&bob).unwrap();
    pubby_sdk::follows::accept_follow_request(
        handler.storage.as_ref(),
        &bob,
        &handler.actor_id,
        &options,
        None,
    )
    .unwrap();
    assert_eq!(
        handler
            .storage
            .get_followers(Some(&handler.actor_id))
            .unwrap()
            .len(),
        1
    );

    let carol = request("https://r.com/users/carol");
    handler.storage.store_follow_request(&carol).unwrap();
    pubby_sdk::follows::reject_follow_request(
        handler.storage.as_ref(),
        &carol,
        &handler.actor_id,
        &options,
    )
    .unwrap();
    assert_eq!(
        handler
            .storage
            .get_followers(Some(&handler.actor_id))
            .unwrap()
            .len(),
        1
    );
}

#[test]
fn test_file_storage_migration() {
    use sha2::Digest as _;
    fn sanitize(v: &str) -> String {
        let h = format!("{:x}", sha2::Sha256::digest(v.as_bytes()));
        let safe: String = v
            .chars()
            .map(|c| {
                if c.is_alphanumeric() || matches!(c, '-' | '_' | '.') {
                    c
                } else {
                    '-'
                }
            })
            .collect();
        let safe: String = safe.trim_matches('-').chars().take(80).collect();
        format!("{safe}-{}", &h[..16])
    }
    let dir = tempfile::tempdir().unwrap();
    let data = dir.path().join("ap");
    let target = "https://blog.example.com/posts/1";
    let actor = "https://r.com/users/alice";
    std::fs::create_dir_all(data.join("followers")).unwrap();
    std::fs::create_dir_all(data.join("interactions").join(sanitize(target))).unwrap();
    // v1-style data: follower without target_actor_id, old-style reply filename.
    std::fs::write(
        data.join("followers").join("alice.json"),
        serde_json::to_string(&json!({
            "actor_id": "https://r.com/users/alice",
            "inbox": "https://r.com/inbox",
            "shared_inbox": "",
            "actor_data": {},
        }))
        .unwrap(),
    )
    .unwrap();
    std::fs::write(
        data.join("interactions")
            .join(sanitize(target))
            .join(format!("reply-{}.json", sanitize(actor))),
        serde_json::to_string(&json!({
            "source_actor_id": "https://r.com/users/alice",
            "target_resource": target,
            "interaction_type": "reply",
            "status": "confirmed",
            "object_id": "https://r.com/posts/9",
        }))
        .unwrap(),
    )
    .unwrap();
    std::fs::write(data.join(".schema_version"), "1").unwrap();

    let storage = FileActivityPubStorage::new(&data, true).unwrap();
    // Reply file renamed by object_id; version bumped to 4.
    // The old-style file was renamed to the object_id-keyed name.
    let target_dir = data.join("interactions").join(sanitize(target));
    let files: Vec<_> = std::fs::read_dir(&target_dir)
        .unwrap()
        .map(|e| e.unwrap().file_name().into_string().unwrap())
        .collect();
    let expected = format!("reply-{}.json", sanitize("https://r.com/posts/9"));
    assert!(files.contains(&expected), "files: {files:?}");
    assert_eq!(
        std::fs::read_to_string(data.join(".schema_version")).unwrap(),
        "4"
    );
    let followers = storage
        .get_followers(Some("https://blog.example.com/ap/actor"))
        .unwrap();
    assert_eq!(followers.len(), 1);
}

#[test]
fn test_file_storage_byte_compat() {
    let dir = tempfile::tempdir().unwrap();
    let data = dir.path().join("ap");
    let storage = FileActivityPubStorage::new(&data, true).unwrap();
    let mut interaction = Interaction::new(
        "https://r.com/u/å",
        "https://t.com/p/1",
        InteractionType::Like,
    );
    interaction.object_id = "https://r.com/o/1".into();
    storage.store_interaction(&interaction).unwrap();
    // ensure_ascii + indent=2 like Python's json.dumps.
    let files: Vec<_> = std::fs::read_dir(data.join("interactions"))
        .unwrap()
        .map(|e| e.unwrap().path())
        .collect();
    let mut hits = 0;
    for f in &files {
        if f.is_dir() {
            for entry in std::fs::read_dir(f).unwrap().flatten() {
                let text = std::fs::read_to_string(entry.path()).unwrap();
                assert!(!text.contains('å'), "must be ensure_ascii: {text}");
                assert!(text.contains("\\u00e5") || !text.chars().any(|c| c as u32 > 127));
                assert!(text.contains("{\n  "), "must be indent=2 pretty: {text}");
                hits += 1;
            }
        }
    }
    assert!(hits > 0);
}

#[test]
fn test_dispatch_extra_paths() {
    use pubby_sdk::server::{dispatch, DispatchOptions, DispatchRequest};
    let dir = tempfile::tempdir().unwrap();
    let handler = make_handler(&dir);
    let opts = DispatchOptions::default();
    let req = |method: &str, path: &str, query: HashMap<String, String>| DispatchRequest {
        method: method.into(),
        path: path.into(),
        query,
        headers: HashMap::new(),
        body: vec![],
        remote_addr: "1.2.3.4".into(),
        request_target: None,
    };
    // Empty webfinger resource → 400.
    let mut q = HashMap::new();
    q.insert("resource".to_string(), String::new());
    let resp = dispatch(
        &handler,
        &req("GET", "/.well-known/webfinger", q),
        "/ap",
        &opts,
    );
    assert_eq!(resp.status, 400);
    // NodeInfo aliases all 200.
    for p in [
        "/nodeinfo/2.1",
        "/nodeinfo/2.0",
        "/nodeinfo/2.0.json",
        "/nodeinfo/2.1.json",
    ] {
        let resp = dispatch(&handler, &req("GET", p, HashMap::new()), "/ap", &opts);
        assert_eq!(resp.status, 200, "{p}");
    }
}

#[test]
fn test_mastodon_mappers() {
    use pubby_sdk::server::mastodon;
    let dir = tempfile::tempdir().unwrap();
    let handler = make_handler(&dir);
    let account = mastodon::actor_to_account(&handler).unwrap();
    assert_eq!(account["acct"], "blog@blog.example.com");
    let activity = json!({
        "id": "https://blog.example.com/activities/1",
        "type": "Create",
        "object": {
            "id": "https://blog.example.com/posts/1",
            "type": "Note",
            "content": "<p>hi</p>",
        },
    });
    let status = mastodon::activity_to_status(&activity, &handler, None).unwrap();
    assert_eq!(status["content"], "<p>hi</p>");
    assert_eq!(status["account"]["username"], "blog");
    // MastodonAPI options override.
    let api = mastodon::MastodonAPI::with_options(
        handler.clone(),
        mastodon::MastodonAPIOptions {
            title: Some("Custom".into()),
            software_name: Some("myapp".into()),
            software_version: Some("9.9".into()),
            ..Default::default()
        },
    );
    let (info, status) = api.instance_v2();
    assert_eq!(status, 200);
    assert_eq!(info["title"], "Custom");
    assert!(info["version"].as_str().unwrap().contains("9.9"));
}

#[test]
fn test_file_storage_reads_python_fixture() {
    // `fixtures/python-filestorage` was produced by the Python
    // `FileActivityPubStorage` (schema v4) — verifies true
    // cross-implementation readability.
    let src = concat!(env!("CARGO_MANIFEST_DIR"), "/fixtures/python-filestorage");
    let dir = tempfile::tempdir().unwrap();
    let dst = dir.path().join("ap");
    // Copy the fixture so the Rust adapter can write/migrate freely.
    fn copy_dir(a: &std::path::Path, b: &std::path::Path) {
        std::fs::create_dir_all(b).unwrap();
        for e in std::fs::read_dir(a).unwrap().flatten() {
            let (fa, fb) = (e.path(), b.join(e.file_name()));
            if fa.is_dir() {
                copy_dir(&fa, &fb);
            } else {
                std::fs::copy(&fa, &fb).unwrap();
            }
        }
    }
    copy_dir(std::path::Path::new(src), &dst);

    let storage = FileActivityPubStorage::new(&dst, true).unwrap();
    assert_eq!(
        std::fs::read_to_string(dst.join(".schema_version")).unwrap(),
        "4"
    );

    let followers = storage
        .get_followers(Some("https://blog.example.com/ap/actor"))
        .unwrap();
    assert_eq!(followers.len(), 1);
    assert_eq!(followers[0].actor_id, "https://r.com/users/alice");

    let interactions = storage
        .get_interactions(
            "https://blog.example.com/posts/1",
            Some(InteractionType::Reply),
            InteractionStatus::Confirmed,
        )
        .unwrap();
    assert_eq!(interactions.len(), 1);
    assert_eq!(interactions[0].object_id, "https://r.com/posts/9");
    assert_eq!(interactions[0].content, "hello from Python");

    // A `dislike` interaction written by the Python file storage reads
    // back through Rust — the additive kind needs no schema migration.
    let dislikes = storage
        .get_interactions(
            "https://blog.example.com/posts/1",
            Some(InteractionType::Dislike),
            InteractionStatus::Confirmed,
        )
        .unwrap();
    assert_eq!(dislikes.len(), 1);
    assert_eq!(
        dislikes[0].source_actor_id,
        "https://lemmy.example/users/alice"
    );

    // Mention index written by Python reads back through Rust.
    let mentioned = storage
        .get_interactions_mentioning(
            "https://blog.example.com/ap/actor",
            None,
            InteractionStatus::Confirmed,
        )
        .unwrap();
    assert_eq!(mentioned.len(), 1);

    let activities = storage.get_activities(10, 0).unwrap();
    assert_eq!(activities.len(), 1);
    assert_eq!(activities[0]["type"], "Create");

    // Verify fixture compatibility regardless of when Python cached the actor.
    let actor = storage
        .get_cached_actor("https://r.com/users/alice", f64::INFINITY)
        .unwrap()
        .unwrap();
    assert_eq!(actor["id"], "https://r.com/users/alice");
}

// ---------- 0.5.1: per-actor endpoint paths, scoped outbox, following
// seam, WebFinger URL resources, InboxOptions ----------

#[test]
fn test_actor_config_endpoint_paths() {
    let cfg = ActorConfig::from_json(&json!({
        "base_url": "https://blog.example.com",
        "username": "alice",
        "actor_path": "/ap/users/alice",
        "inbox_path": "/ap/users/alice/inbox",
        "outbox_path": "/ap/users/alice/outbox",
        "followers_path": "/ap/users/alice/followers",
        "following_path": "/ap/users/alice/following",
    }))
    .unwrap();
    let dir = tempfile::tempdir().unwrap();
    let storage = Arc::new(FileActivityPubStorage::new(dir.path(), true).unwrap());
    let (priv_key, _) = generate_rsa_keypair(2048).unwrap();
    let h = ActivityPubHandler::new(storage, cfg, priv_key, HandlerOptions::default()).unwrap();

    assert_eq!(h.inbox_url, "https://blog.example.com/ap/users/alice/inbox");
    assert_eq!(
        h.outbox_url,
        "https://blog.example.com/ap/users/alice/outbox"
    );
    assert_eq!(
        h.followers_url,
        "https://blog.example.com/ap/users/alice/followers"
    );
    assert_eq!(
        h.following_url,
        "https://blog.example.com/ap/users/alice/following"
    );
    // The shared inbox always stays on the prefix route.
    assert_eq!(h.shared_inbox_url, "https://blog.example.com/ap/inbox");

    let doc = h.get_actor_document();
    assert_eq!(doc["inbox"], h.inbox_url);
    assert_eq!(doc["outbox"], h.outbox_url);
    assert_eq!(doc["followers"], h.followers_url);
    assert_eq!(doc["following"], h.following_url);
    assert_eq!(doc["endpoints"]["sharedInbox"], h.shared_inbox_url);
}

#[test]
fn test_actor_config_endpoint_paths_default_unchanged() {
    let dir = tempfile::tempdir().unwrap();
    let h = make_handler(&dir);
    assert_eq!(h.inbox_url, "https://blog.example.com/ap/inbox");
    assert_eq!(h.outbox_url, "https://blog.example.com/ap/outbox");
    assert_eq!(h.followers_url, "https://blog.example.com/ap/followers");
    assert_eq!(h.following_url, "https://blog.example.com/ap/following");
}

#[test]
fn test_outbox_is_actor_scoped() {
    let dir = tempfile::tempdir().unwrap();
    let h = make_handler(&dir);
    h.storage
        .store_activity(
            "https://blog.example.com/ap/actor/activities/1",
            &json!({
                "id": "https://blog.example.com/ap/actor/activities/1",
                "type": "Create",
                "actor": "https://blog.example.com/ap/actor",
            }),
        )
        .unwrap();
    h.storage
        .store_activity(
            "https://blog.example.com/ap/users/bob/activities/2",
            &json!({
                "id": "https://blog.example.com/ap/users/bob/activities/2",
                "type": "Create",
                "actor": "https://blog.example.com/ap/users/bob",
            }),
        )
        .unwrap();

    let outbox = h.get_outbox(None, None).unwrap();
    let items = outbox["orderedItems"].as_array().unwrap();
    assert_eq!(items.len(), 1);
    assert_eq!(
        items[0]["id"],
        "https://blog.example.com/ap/actor/activities/1"
    );
}

/// Storage wrapper that returns a populated `following` list — verifies
/// the handler renders the storage-provided items.
struct FollowingStorage {
    inner: FileActivityPubStorage,
    following: Vec<String>,
}

impl ActivityPubStorage for FollowingStorage {
    fn store_follower(&self, f: &Follower) -> Result<()> {
        self.inner.store_follower(f)
    }
    fn remove_follower(&self, actor_id: &str, target: &str) -> Result<()> {
        self.inner.remove_follower(actor_id, target)
    }
    fn get_followers(&self, actor_id: Option<&str>) -> Result<Vec<Follower>> {
        self.inner.get_followers(actor_id)
    }
    fn get_following(&self, _a: &str, _l: usize, _o: usize) -> Result<Vec<String>> {
        Ok(self.following.clone())
    }
    fn store_interaction(&self, i: &Interaction) -> Result<()> {
        self.inner.store_interaction(i)
    }
    fn delete_interaction(&self, a: &str, t: &str, ty: InteractionType) -> Result<()> {
        self.inner.delete_interaction(a, t, ty)
    }
    fn get_interactions(
        &self,
        t: &str,
        ty: Option<InteractionType>,
        s: InteractionStatus,
    ) -> Result<Vec<Interaction>> {
        self.inner.get_interactions(t, ty, s)
    }
    fn store_activity(&self, id: &str, data: &Value) -> Result<()> {
        self.inner.store_activity(id, data)
    }
    fn get_activities(&self, l: usize, o: usize) -> Result<Vec<Value>> {
        self.inner.get_activities(l, o)
    }
    fn cache_remote_actor(
        &self,
        id: &str,
        data: &Value,
        fetched: Option<chrono::DateTime<chrono::Utc>>,
    ) -> Result<()> {
        self.inner.cache_remote_actor(id, data, fetched)
    }
    fn get_cached_actor(&self, id: &str, age: f64) -> Result<Option<Value>> {
        self.inner.get_cached_actor(id, age)
    }
}

#[test]
fn test_following_collection() {
    let dir = tempfile::tempdir().unwrap();
    let h = make_handler(&dir);
    // Default storage: empty following collection (back-compat).
    let coll = h.get_following_collection().unwrap();
    assert_eq!(coll["type"], "OrderedCollection");
    assert_eq!(coll["totalItems"], 0);

    // Overridden storage: items flow into the collection.
    let storage = Arc::new(FollowingStorage {
        inner: FileActivityPubStorage::new(dir.path(), true).unwrap(),
        following: vec![
            "https://r.com/users/alice".to_string(),
            "https://r.com/users/bob".to_string(),
        ],
    });
    let (priv_key, _) = generate_rsa_keypair(2048).unwrap();
    let h2 = ActivityPubHandler::new(storage, make_config(), priv_key, HandlerOptions::default())
        .unwrap();
    let coll2 = h2.get_following_collection().unwrap();
    assert_eq!(coll2["totalItems"], 2);
    assert_eq!(coll2["orderedItems"][1], "https://r.com/users/bob");
}

#[test]
fn test_webfinger_url_resources() {
    let dir = tempfile::tempdir().unwrap();
    let h = make_handler(&dir);
    let actor_url = "https://blog.example.com/ap/actor";

    // acct: forms still work (unchanged).
    assert!(h.is_valid_webfinger_resource(Some("acct:blog@blog.example.com")));
    assert!(h.is_valid_webfinger_resource(Some("acct:@blog@blog.example.com")));

    // URL resource matching the actor document URL.
    assert!(h.is_valid_webfinger_resource(Some(actor_url)));
    let jrd = h.get_webfinger_response(Some(actor_url)).unwrap();
    assert_eq!(jrd["subject"], "acct:blog@blog.example.com");

    // Foreign URLs and unrelated local URLs are rejected.
    assert!(!h.is_valid_webfinger_resource(Some("https://other.example.com/ap/actor")));
    assert!(!h.is_valid_webfinger_resource(Some("https://blog.example.com/ap/users/bob")));
}

#[test]
fn test_multi_webfinger_url_resources() {
    let dir = tempfile::tempdir().unwrap();
    let instance = make_handler(&dir);
    let bob_storage = Arc::new(FileActivityPubStorage::new(dir.path(), true).unwrap());
    let (bob_key, _) = generate_rsa_keypair(2048).unwrap();
    let bob_cfg = ActorConfig::from_json(&json!({
        "base_url": "https://blog.example.com",
        "username": "bob",
        "actor_path": "/ap/users/bob",
    }))
    .unwrap();
    let bob = Arc::new(
        ActivityPubHandler::new(bob_storage, bob_cfg, bob_key, HandlerOptions::default()).unwrap(),
    );
    let bob_c = bob.clone();
    let multi = MultiActorHandler::new(
        instance,
        Arc::new(move |u: &str| {
            Ok(if u.eq_ignore_ascii_case("bob") {
                Some(bob_c.clone())
            } else {
                None
            })
        }),
        "/ap/users/{username}",
    );

    let jrd = multi
        .get_webfinger_response(Some("https://blog.example.com/ap/users/bob"))
        .unwrap();
    assert_eq!(jrd["subject"], "acct:bob@blog.example.com");

    // The instance actor's own URL resolves too.
    let jrd = multi
        .get_webfinger_response(Some("https://blog.example.com/ap/actor"))
        .unwrap();
    assert_eq!(jrd["subject"], "acct:blog@blog.example.com");

    // Unknown user / foreign URL / sub-path → None.
    assert!(multi
        .get_webfinger_response(Some("https://blog.example.com/ap/users/carol"))
        .is_none());
    assert!(multi
        .get_webfinger_response(Some("https://other.example.com/ap/users/bob"))
        .is_none());
    assert!(multi
        .get_webfinger_response(Some("https://blog.example.com/ap/users/bob/outbox"))
        .is_none());
}

#[test]
fn test_dispatch_multi_actor_case_variant() {
    use pubby_sdk::server::dispatch_multi;
    let dir = tempfile::tempdir().unwrap();
    let instance = make_handler(&dir);
    let bob_storage = Arc::new(FileActivityPubStorage::new(dir.path(), true).unwrap());
    let (bob_key, _) = generate_rsa_keypair(2048).unwrap();
    let bob_cfg = ActorConfig::from_json(&json!({
        "base_url": "https://blog.example.com",
        "username": "bob",
        "actor_path": "/ap/users/bob",
        "inbox_path": "/ap/users/bob/inbox",
        "outbox_path": "/ap/users/bob/outbox",
        "followers_path": "/ap/users/bob/followers",
        "following_path": "/ap/users/bob/following",
    }))
    .unwrap();
    let bob = Arc::new(
        ActivityPubHandler::new(bob_storage, bob_cfg, bob_key, HandlerOptions::default()).unwrap(),
    );
    let bob_c = bob.clone();
    let multi = MultiActorHandler::new(
        instance,
        Arc::new(move |u: &str| {
            Ok(if u.eq_ignore_ascii_case("bob") {
                Some(bob_c.clone())
            } else {
                None
            })
        }),
        "/ap/users/{username}",
    );
    let opts = DispatchOptions::default();
    let req = |path: &str| DispatchRequest {
        method: "GET".into(),
        path: path.into(),
        query: HashMap::new(),
        headers: HashMap::new(),
        body: vec![],
        remote_addr: "1.2.3.4".into(),
        request_target: None,
    };
    let body = |resp: &pubby_sdk::server::HttpResp| -> Value {
        serde_json::from_slice(&resp.body).unwrap()
    };

    // Canonical casing serves the actor document untouched.
    let resp = dispatch_multi(&multi, &req("/ap/users/bob"), "/ap", &opts);
    assert_eq!(resp.status, 200);
    let doc = body(&resp);
    assert_eq!(doc["id"], "https://blog.example.com/ap/users/bob");
    assert!(doc.get("movedTo").is_none());

    // A case-variant request resolves the same actor but must get a
    // document whose `id` matches the requested URI, marked movedTo
    // the canonical actor so remotes migrate the stale record.
    let resp = dispatch_multi(&multi, &req("/ap/users/Bob"), "/ap", &opts);
    assert_eq!(resp.status, 200);
    let doc = body(&resp);
    assert_eq!(doc["id"], "https://blog.example.com/ap/users/Bob");
    assert_eq!(
        doc["movedTo"],
        json!("https://blog.example.com/ap/users/bob")
    );
    assert_eq!(
        doc["outbox"],
        json!("https://blog.example.com/ap/users/Bob/outbox")
    );
    assert_eq!(
        doc["followers"],
        json!("https://blog.example.com/ap/users/Bob/followers")
    );
    assert_eq!(
        doc["publicKey"]["id"],
        json!("https://blog.example.com/ap/users/Bob#main-key")
    );
    assert_eq!(
        doc["publicKey"]["owner"],
        json!("https://blog.example.com/ap/users/Bob")
    );
    // Non-actor-id URLs (the human profile) stay canonical.
    assert_eq!(doc["preferredUsername"], json!("bob"));
}

#[test]
fn test_inbox_options_with_options() {
    use pubby_sdk::handlers::{InboxOptions, InboxProcessor};
    use std::time::Duration;

    let dir = tempfile::tempdir().unwrap();
    let storage = Arc::new(FileActivityPubStorage::new(dir.path(), true).unwrap());
    let (priv_key, _) = generate_rsa_keypair(2048).unwrap();

    let mut opts = InboxOptions::new(
        storage.clone(),
        "https://blog.example.com/ap/actor",
        priv_key.clone(),
        "https://blog.example.com/ap/actor#main-key",
    );
    opts.strict_attribution = true;
    opts.auto_approve_quotes = false;
    opts.blocked_instances = Some(vec!["bad.example".to_string()]);
    opts.http_client = pubby_sdk::http::HttpClient::new(Duration::from_secs(5));
    let proc = InboxProcessor::with_options(opts);
    assert_eq!(proc.actor_id, "https://blog.example.com/ap/actor");
    assert!(proc.strict_attribution);
    assert!(!proc.auto_approve_quotes);
    assert_eq!(
        proc.blocked_instances,
        Some(vec!["bad.example".to_string()])
    );
    // user_agent defaulted from the actor id.
    assert!(!proc.user_agent.is_empty());
}

// ---------- Threadiverse primitives: audience, group actor fields,
// nested Announce, Dislike ----------

fn cache_actor(handler: &ActivityPubHandler, actor_id: &str) {
    handler
        .storage
        .cache_remote_actor(
            actor_id,
            &json!({
                "id": actor_id,
                "type": "Person",
                "preferredUsername": "alice",
                "inbox": format!("{actor_id}/inbox"),
            }),
            None,
        )
        .unwrap();
}

#[test]
fn test_actor_document_group_fields() {
    let dir = tempfile::tempdir().unwrap();
    let storage = Arc::new(FileActivityPubStorage::new(dir.path(), true).unwrap());
    let (priv_key, _) = generate_rsa_keypair(2048).unwrap();
    let cfg = ActorConfig::from_json(&json!({
        "base_url": "https://blog.example.com",
        "username": "selfhost",
        "type": "Group",
        "attributed_to": "https://blog.example.com/ap/users/selfhost/collections/moderators",
        "discoverable": false,
    }))
    .unwrap();
    let handler =
        ActivityPubHandler::new(storage, cfg, priv_key, HandlerOptions::default()).unwrap();
    let doc = handler.get_actor_document();
    assert_eq!(doc["type"], "Group");
    assert_eq!(
        doc["attributedTo"],
        "https://blog.example.com/ap/users/selfhost/collections/moderators"
    );
    assert_eq!(doc["discoverable"], false);
}

#[test]
fn test_actor_document_defaults_unchanged() {
    let dir = tempfile::tempdir().unwrap();
    let handler = make_handler(&dir);
    let doc = handler.get_actor_document();
    assert_eq!(doc["discoverable"], true);
    assert!(doc.get("attributedTo").is_none());
}

#[test]
fn test_build_dislike_activity() {
    let act = build_dislike_activity(
        "https://blog.example.com/ap/actor",
        "https://r.com/posts/1",
        None,
        None,
        Some("https://blog.example.com/acts/d1"),
        Some(&json!("2025-03-14T12:00:00+00:00")),
        None,
    );
    assert_eq!(act["type"], "Dislike");
    assert_eq!(act["object"], "https://r.com/posts/1");
    assert_eq!(act["id"], "https://blog.example.com/acts/d1");
    assert_eq!(act["published"], "2025-03-14T12:00:00+00:00");
    assert_eq!(act["to"][0], AS_PUBLIC);
}

#[test]
fn test_build_announce_activity_nested() {
    let inner = json!({
        "id": "https://lemmy.example/activities/create/1",
        "type": "Create",
        "actor": "https://lemmy.example/u/poster",
        "object": {
            "id": "https://lemmy.example/post/1",
            "type": "Page",
            "name": "Hello",
            "audience": "https://lemmy.example/c/selfhost",
        },
    });
    let act = build_announce_activity_nested(
        "https://lemmy.example/c/selfhost",
        &inner,
        Some(vec![AS_PUBLIC.to_string()]),
        Some(vec!["https://lemmy.example/c/selfhost/followers".into()]),
        Some("https://lemmy.example/activities/announce/1"),
        Some(&json!("2025-03-14T12:00:01+00:00")),
        None,
    );
    assert_eq!(act["type"], "Announce");
    // The inner payload is preserved verbatim.
    assert_eq!(act["object"], inner);
    assert_eq!(act["cc"][0], "https://lemmy.example/c/selfhost/followers");
}

#[test]
fn test_dislike_inbox_stores_interaction() {
    let dir = tempfile::tempdir().unwrap();
    let handler = make_handler(&dir);
    cache_actor(&handler, "https://r.com/users/alice");
    let activity = json!({
        "id": "https://r.com/acts/d1",
        "type": "Dislike",
        "actor": "https://r.com/users/alice",
        "object": "https://blog.example.com/posts/1",
    });
    handler
        .process_inbox_activity(&activity, "POST", "/ap/inbox", None, None, true)
        .unwrap();
    let interactions = handler
        .storage
        .get_interactions(
            "https://blog.example.com/posts/1",
            Some(InteractionType::Dislike),
            InteractionStatus::Confirmed,
        )
        .unwrap();
    assert_eq!(interactions.len(), 1);
    assert_eq!(interactions[0].interaction_type, InteractionType::Dislike);
    assert_eq!(interactions[0].source_actor_id, "https://r.com/users/alice");
}

#[test]
fn test_undo_dislike_deletes_interaction() {
    let dir = tempfile::tempdir().unwrap();
    let handler = make_handler(&dir);
    cache_actor(&handler, "https://r.com/users/alice");
    let dislike = json!({
        "id": "https://r.com/acts/d1",
        "type": "Dislike",
        "actor": "https://r.com/users/alice",
        "object": "https://blog.example.com/posts/1",
    });
    handler
        .process_inbox_activity(&dislike, "POST", "/ap/inbox", None, None, true)
        .unwrap();
    let undo = json!({
        "id": "https://r.com/acts/u1",
        "type": "Undo",
        "actor": "https://r.com/users/alice",
        "object": dislike,
    });
    handler
        .process_inbox_activity(&undo, "POST", "/ap/inbox", None, None, true)
        .unwrap();
    let interactions = handler
        .storage
        .get_interactions(
            "https://blog.example.com/posts/1",
            Some(InteractionType::Dislike),
            InteractionStatus::Confirmed,
        )
        .unwrap();
    assert!(interactions.is_empty());
}

#[test]
fn test_announce_nested_create_targets_inner_object() {
    let dir = tempfile::tempdir().unwrap();
    let handler = make_handler(&dir);
    cache_actor(&handler, "https://lemmy.example/c/selfhost");
    let activity = json!({
        "id": "https://lemmy.example/activities/announce/1",
        "type": "Announce",
        "actor": "https://lemmy.example/c/selfhost",
        "object": {
            "id": "https://lemmy.example/activities/create/1",
            "type": "Create",
            "actor": "https://lemmy.example/u/poster",
            "object": {
                "id": "https://blog.example.com/posts/9",
                "type": "Page",
            },
        },
    });
    handler
        .process_inbox_activity(&activity, "POST", "/ap/inbox", None, None, true)
        .unwrap();
    let interactions = handler
        .storage
        .get_interactions(
            "https://blog.example.com/posts/9",
            Some(InteractionType::Boost),
            InteractionStatus::Confirmed,
        )
        .unwrap();
    assert_eq!(interactions.len(), 1);
    // The boost targets the inner object — never the Create activity.
    assert_eq!(
        interactions[0].target_resource,
        "https://blog.example.com/posts/9"
    );

    // Nothing stored under the Create activity id.
    let bogus = handler
        .storage
        .get_interactions(
            "https://lemmy.example/activities/create/1",
            Some(InteractionType::Boost),
            InteractionStatus::Confirmed,
        )
        .unwrap();
    assert!(bogus.is_empty());
}

#[test]
fn test_announce_nested_non_create_dropped() {
    for nested in ["Like", "Delete", "Update", "Undo", "Block"] {
        let dir = tempfile::tempdir().unwrap();
        let handler = make_handler(&dir);
        cache_actor(&handler, "https://lemmy.example/c/selfhost");
        let activity = json!({
            "id": format!("https://lemmy.example/activities/announce/{nested}"),
            "type": "Announce",
            "actor": "https://lemmy.example/c/selfhost",
            "object": {
                "id": format!("https://lemmy.example/activities/{nested}/1"),
                "type": nested,
                "actor": "https://lemmy.example/u/poster",
                "object": "https://blog.example.com/posts/1",
            },
        });
        handler
            .process_inbox_activity(&activity, "POST", "/ap/inbox", None, None, true)
            .unwrap();
        // No interaction of any kind is recorded — the nested activity is
        // unsigned by its claimed actor.
        let interactions = handler
            .storage
            .get_interactions(
                "https://blog.example.com/posts/1",
                None,
                InteractionStatus::Confirmed,
            )
            .unwrap();
        assert!(
            interactions.is_empty(),
            "nested {nested} must not be recorded"
        );
    }
}

#[test]
fn test_announce_bare_embedded_object_unchanged() {
    // Bare objects still boost their id — including object types the SDK
    // does not enumerate, such as `Question` (Mastodon polls),
    // `Document`, `Person` and `Group`.
    for object_type in ["Note", "Question", "Document", "Person", "Group"] {
        let dir = tempfile::tempdir().unwrap();
        let handler = make_handler(&dir);
        cache_actor(&handler, "https://r.com/users/alice");
        let activity = json!({
            "id": format!("https://r.com/acts/a1-{object_type}"),
            "type": "Announce",
            "actor": "https://r.com/users/alice",
            "object": {
                "id": "https://blog.example.com/posts/11",
                "type": object_type,
            },
        });
        handler
            .process_inbox_activity(&activity, "POST", "/ap/inbox", None, None, true)
            .unwrap();
        let interactions = handler
            .storage
            .get_interactions(
                "https://blog.example.com/posts/11",
                Some(InteractionType::Boost),
                InteractionStatus::Confirmed,
            )
            .unwrap();
        assert_eq!(
            interactions.len(),
            1,
            "bare {object_type} must still be boosted"
        );
    }
}

#[test]
fn test_announce_list_typed_inner_object_boosted() {
    // JSON-LD allows `type` to be a list. A list-typed bare object is
    // treated as unknown and boosted, mirroring the Python SDK.
    let dir = tempfile::tempdir().unwrap();
    let handler = make_handler(&dir);
    cache_actor(&handler, "https://r.com/users/alice");
    let activity = json!({
        "id": "https://r.com/acts/a1-list-type",
        "type": "Announce",
        "actor": "https://r.com/users/alice",
        "object": {
            "id": "https://blog.example.com/posts/12",
            "type": ["Note"],
        },
    });
    handler
        .process_inbox_activity(&activity, "POST", "/ap/inbox", None, None, true)
        .unwrap();
    let interactions = handler
        .storage
        .get_interactions(
            "https://blog.example.com/posts/12",
            Some(InteractionType::Boost),
            InteractionStatus::Confirmed,
        )
        .unwrap();
    assert_eq!(
        interactions.len(),
        1,
        "list-typed bare object must be boosted"
    );
}

#[test]
fn test_announce_whitespace_padded_types() {
    // Whitespace-padded nested types match case-insensitively after
    // trimming, mirroring the Python SDK: a padded `Like` is dropped, a
    // padded `Create` targets the inner object.
    let dir = tempfile::tempdir().unwrap();
    let handler = make_handler(&dir);
    cache_actor(&handler, "https://r.com/users/alice");
    let padded_like = json!({
        "id": "https://r.com/acts/a1-padded-like",
        "type": "Announce",
        "actor": "https://r.com/users/alice",
        "object": {
            "id": "https://r.com/acts/like/2",
            "type": " Like ",
            "actor": "https://r.com/users/poster",
            "object": "https://blog.example.com/posts/1",
        },
    });
    handler
        .process_inbox_activity(&padded_like, "POST", "/ap/inbox", None, None, true)
        .unwrap();
    let interactions = handler
        .storage
        .get_interactions(
            "https://blog.example.com/posts/1",
            None,
            InteractionStatus::Confirmed,
        )
        .unwrap();
    assert!(interactions.is_empty(), "padded Like must not be recorded");

    let padded_create = json!({
        "id": "https://r.com/acts/a1-padded-create",
        "type": "Announce",
        "actor": "https://r.com/users/alice",
        "object": {
            "id": "https://r.com/acts/create/3",
            "type": " create ",
            "actor": "https://r.com/users/poster",
            "object": {
                "id": "https://blog.example.com/posts/13",
                "type": "Page",
            },
        },
    });
    handler
        .process_inbox_activity(&padded_create, "POST", "/ap/inbox", None, None, true)
        .unwrap();
    let interactions = handler
        .storage
        .get_interactions(
            "https://blog.example.com/posts/13",
            Some(InteractionType::Boost),
            InteractionStatus::Confirmed,
        )
        .unwrap();
    assert_eq!(
        interactions.len(),
        1,
        "padded Create must target the inner object"
    );
}

#[test]
fn test_announce_non_string_id_ignored() {
    // A bare object whose `id` is not a string is treated as having no
    // id — no interaction, mirroring the Python SDK.
    let dir = tempfile::tempdir().unwrap();
    let handler = make_handler(&dir);
    cache_actor(&handler, "https://r.com/users/alice");
    let activity = json!({
        "id": "https://r.com/acts/a1-bad-id",
        "type": "Announce",
        "actor": "https://r.com/users/alice",
        "object": {
            "id": {"href": "https://blog.example.com/posts/14"},
            "type": "Note",
        },
    });
    handler
        .process_inbox_activity(&activity, "POST", "/ap/inbox", None, None, true)
        .unwrap();
    let interactions = handler
        .storage
        .get_interactions(
            "https://blog.example.com/posts/14",
            None,
            InteractionStatus::Confirmed,
        )
        .unwrap();
    assert!(
        interactions.is_empty(),
        "non-string id must not be recorded"
    );
}

#[test]
fn test_announce_unknown_activity_shaped_type_dropped() {
    // An unknown type carrying both `actor` and `object` has the shape of
    // an activity, not a bare object — it is unsigned by its claimed
    // actor, so it is dropped.
    let dir = tempfile::tempdir().unwrap();
    let handler = make_handler(&dir);
    cache_actor(&handler, "https://lemmy.example/c/selfhost");
    let activity = json!({
        "id": "https://lemmy.example/activities/announce/lock",
        "type": "Announce",
        "actor": "https://lemmy.example/c/selfhost",
        "object": {
            "id": "https://lemmy.example/activities/lock/1",
            "type": "Lock",
            "actor": "https://lemmy.example/u/poster",
            "object": "https://blog.example.com/posts/1",
        },
    });
    handler
        .process_inbox_activity(&activity, "POST", "/ap/inbox", None, None, true)
        .unwrap();
    let interactions = handler
        .storage
        .get_interactions(
            "https://blog.example.com/posts/1",
            None,
            InteractionStatus::Confirmed,
        )
        .unwrap();
    assert!(interactions.is_empty());
}

#[test]
fn test_dislike_file_storage_roundtrip() {
    let dir = tempfile::tempdir().unwrap();
    let storage = FileActivityPubStorage::new(dir.path(), true).unwrap();
    let interaction = Interaction::new(
        "https://lemmy.example/users/alice",
        "https://blog.example.com/posts/1",
        InteractionType::Dislike,
    );
    storage.store_interaction(&interaction).unwrap();
    let interactions = storage
        .get_interactions(
            "https://blog.example.com/posts/1",
            Some(InteractionType::Dislike),
            InteractionStatus::Confirmed,
        )
        .unwrap();
    assert_eq!(interactions.len(), 1);
    assert_eq!(interactions[0].interaction_type, InteractionType::Dislike);
}

#[test]
fn test_renderer_counts_downvotes() {
    let renderer = pubby_sdk::render::InteractionsRenderer::new();
    let like = Interaction::new(
        "https://r.com/u/bob",
        "https://blog.example.com/posts/1",
        InteractionType::Like,
    );
    let dislike = Interaction::new(
        "https://r.com/u/dave",
        "https://blog.example.com/posts/1",
        InteractionType::Dislike,
    );
    let html = renderer.render_interactions(&[like, dislike], None);
    assert!(html.contains("⭐ 1"), "missing like counter: {html}");
    assert!(html.contains("👎 1"), "missing downvote counter: {html}");
}

#[test]
fn test_renderer_hides_zero_downvotes() {
    // The downvote counter is hidden when no dislikes exist, so hosts
    // that never receive a Dislike do not show a permanent `👎 0`.
    let renderer = pubby_sdk::render::InteractionsRenderer::new();
    let like = Interaction::new(
        "https://r.com/u/bob",
        "https://blog.example.com/posts/1",
        InteractionType::Like,
    );
    let html = renderer.render_interactions(&[like], None);
    assert!(html.contains("⭐ 1"), "missing like counter: {html}");
    assert!(
        !html.contains('👎'),
        "zero-downvote counter should be hidden: {html}"
    );
}
