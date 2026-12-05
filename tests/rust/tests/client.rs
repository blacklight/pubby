//! Client-side remote actor fetch tests.

use std::io::{Read, Write};
use std::net::TcpListener;
use std::thread;
use std::time::Duration;

use pubby_sdk::client::ResolveInboxOptions;
use pubby_sdk::http::HttpClient;
use pubby_sdk::{resolve_actor_inbox, FileActivityPubStorage};
use serde_json::json;

#[test]
fn actor_fetch_uses_single_activitypub_accept_type() {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let port = listener.local_addr().unwrap().port();
    let actor_url = format!("http://127.0.0.1:{port}/users/alice");
    let inbox_url = format!("{actor_url}/inbox");

    let response_body = json!({
        "id": actor_url,
        "type": "Person",
        "inbox": inbox_url,
    })
    .to_string();
    let response = format!(
        "HTTP/1.1 200 OK\r\nContent-Type: application/activity+json\r\nContent-Length: {}\r\n\r\n{}",
        response_body.len(),
        response_body
    );
    let (tx, rx) = std::sync::mpsc::channel();
    let server = thread::spawn(move || {
        let (mut stream, _) = listener.accept().unwrap();
        let mut received = Vec::new();
        let mut buf = [0u8; 4096];
        while !received.windows(4).any(|w| w == b"\r\n\r\n") {
            match stream.read(&mut buf) {
                Ok(0) | Err(_) => return,
                Ok(n) => received.extend_from_slice(&buf[..n]),
            }
        }
        tx.send(String::from_utf8_lossy(&received).to_string())
            .unwrap();
        stream.write_all(response.as_bytes()).unwrap();
        stream.flush().unwrap();
    });

    let dir = tempfile::tempdir().unwrap();
    let storage = FileActivityPubStorage::new(dir.path(), true).unwrap();
    let client = HttpClient::new_relaxed(Duration::from_secs(5));
    let actor_url = format!("http://127.0.0.1:{port}/users/alice");
    let inbox = resolve_actor_inbox(
        &actor_url,
        &storage,
        &ResolveInboxOptions::default(),
        &client,
    );

    assert_eq!(inbox, Some(format!("{actor_url}/inbox")));
    let head = rx.recv_timeout(Duration::from_secs(2)).unwrap();
    let accept = head
        .lines()
        .find_map(|line| {
            let (name, value) = line.split_once(':')?;
            name.eq_ignore_ascii_case("accept")
                .then(|| value.trim().to_string())
        })
        .expect("request should carry an Accept header");
    assert_eq!(accept, "application/activity+json");
    server.join().unwrap();
}
