//! JSON-LD → RDF canonicalization (URDNA2015 / RDFC-1.0).
//!
//! The building block for Linked-Data Signature (`RsaSignature2017`)
//! verification: the signed bytes are SHA-256 digests of the URDNA2015
//! canonical N-Quads form of the document and of its signature options.
//! This mirrors Mastodon's `JsonLdHelper#canonicalize`
//! (`JSON::LD::API.toRdf` + `graph.dump(:normalize)`).
//!
//! Remote contexts are fetched through the SDK's [`HttpClient`] (with
//! the same SSRF guards as every other fetch) and cached for the
//! process lifetime. The `https://w3id.org/identity/v1` context — the
//! one LD-signature options are interpreted against — is bundled:
//! its home (`web-payments.org`) is unreachable from a growing number
//! of networks, and the document has been frozen since 2016.

use std::collections::HashMap;
use std::sync::Mutex;

use json_ld::{JsonLdDocument, JsonLdLoader, JsonLdProcessor};
use rdf_syntax::{Iri, IriBuf};

use crate::error::{ActivityPubError, Result};
use crate::http::HttpClient;

/// The context LD-signature options are canonicalized against.
pub const IDENTITY_CONTEXT: &str = "https://w3id.org/identity/v1";

/// The bundled `identity/v1` context document.
const IDENTITY_CONTEXT_DOC: &str = include_str!("contexts/identity-v1.jsonld");

/// A `JsonLdLoader` backed by the SDK's HTTP client, with a
/// process-lifetime cache and the bundled identity context.
pub struct ContextLoader {
    http_client: HttpClient,
    cache: Mutex<HashMap<String, Option<JsonLdDocument>>>,
}

impl ContextLoader {
    pub fn new(http_client: HttpClient) -> Self {
        ContextLoader {
            http_client,
            cache: Mutex::new(HashMap::new()),
        }
    }

    /// Pre-seed the cache with a document — for hosts that pin
    /// contexts, and for offline tests.
    pub fn preseed(&self, url: &str, value: serde_json::Value) -> Result<()> {
        let doc = JsonLdDocument {
            url: Some(
                IriBuf::from_string(url.to_string())
                    .map_err(|e| ActivityPubError::General(format!("invalid context IRI: {e}")))?,
            ),
            content_type: None,
            context_url: None,
            profile: Default::default(),
            source: None,
            document: to_json_syntax(value)?,
        };
        self.cache
            .lock()
            .unwrap()
            .insert(url.to_string(), Some(doc));
        Ok(())
    }

    fn bundled_identity_document() -> Result<JsonLdDocument> {
        let value: serde_json::Value = serde_json::from_str(IDENTITY_CONTEXT_DOC)?;
        Ok(JsonLdDocument {
            url: Some(
                IriBuf::from_string(IDENTITY_CONTEXT.to_string()).map_err(|e| {
                    ActivityPubError::General(format!("invalid bundled context IRI: {e}"))
                })?,
            ),
            content_type: None,
            context_url: None,
            profile: Default::default(),
            source: None,
            document: to_json_syntax(value)?,
        })
    }
}

fn to_json_syntax(value: serde_json::Value) -> Result<json_ld::json_syntax::JsonValue> {
    json_ld::syntax::to_value(value)
        .map_err(|e| ActivityPubError::General(format!("invalid JSON-LD document: {e}")))
}

impl JsonLdLoader for ContextLoader {
    fn load(&self, url: &Iri) -> std::result::Result<JsonLdDocument, json_ld::JsonLdLoadError> {
        let url_str = url.to_string();
        let iri_buf = IriBuf::from_string(url_str.clone()).map_err(|e| {
            // `url` is a validated IRI, so re-parsing cannot fail; the
            // fallback only satisfies the error constructor.
            let fallback = IriBuf::from_string("urn:invalid".to_string()).expect("valid IRI");
            json_ld::JsonLdLoadError::new(fallback, std::io::Error::other(e.to_string()))
        })?;

        if let Some(cached) = self.cache.lock().unwrap().get(&url_str) {
            if let Some(doc) = cached {
                return Ok(doc.clone());
            }
            return Err(json_ld::JsonLdLoadError::new(
                iri_buf,
                std::io::Error::other("context previously failed to load"),
            ));
        }

        // The identity context is served from the bundled copy: its
        // origin is unreachable from some networks, and the document
        // is frozen — no fetch, no cache entry needed.
        let bare = url_str.trim_end_matches('/');
        if bare == IDENTITY_CONTEXT.trim_end_matches('/')
            || bare
                == IDENTITY_CONTEXT
                    .trim_end_matches('/')
                    .replace("https", "http")
        {
            let doc = Self::bundled_identity_document().map_err(|e| {
                json_ld::JsonLdLoadError::new(iri_buf, std::io::Error::other(e.to_string()))
            })?;
            self.cache
                .lock()
                .unwrap()
                .insert(url_str, Some(doc.clone()));
            return Ok(doc);
        }

        let headers: HashMap<String, String> =
            [("Accept".to_string(), "application/ld+json".to_string())]
                .into_iter()
                .collect();
        let loaded = (|| -> Result<JsonLdDocument> {
            let resp = self.http_client.get(&url_str, &headers)?;
            if !resp.is_success() {
                return Err(ActivityPubError::General(format!(
                    "context fetch returned status {}",
                    resp.status
                )));
            }
            let value: serde_json::Value = resp.json()?;
            Ok(JsonLdDocument {
                url: Some(iri_buf.clone()),
                content_type: None,
                context_url: None,
                profile: Default::default(),
                source: None,
                document: to_json_syntax(value)?,
            })
        })();

        // Positive results only: a transient failure should be retried
        // on the next verification, not poisoned into the cache.
        match loaded {
            Ok(doc) => {
                self.cache
                    .lock()
                    .unwrap()
                    .insert(url_str, Some(doc.clone()));
                Ok(doc)
            }
            Err(e) => Err(json_ld::JsonLdLoadError::new(
                iri_buf,
                std::io::Error::other(e.to_string()),
            )),
        }
    }
}

/// Convert a JSON-LD document to its URDNA2015 canonical N-Quads form,
/// fetching remote contexts through a fresh loader.
pub fn canonicalize(value: &serde_json::Value, http_client: &HttpClient) -> Result<String> {
    canonicalize_with(value, &ContextLoader::new(http_client.clone()))
}

/// [`canonicalize`] against a caller-provided loader — hosts that pin
/// contexts, and tests, can share a pre-seeded loader.
pub fn canonicalize_with(value: &serde_json::Value, loader: &ContextLoader) -> Result<String> {
    let document = JsonLdDocument {
        url: None,
        content_type: None,
        context_url: None,
        profile: Default::default(),
        source: None,
        document: to_json_syntax(value.clone())?,
    };
    let generator = rdf_syntax::generator::BlankIdGenerator::new();
    let quads = document
        .to_rdf(loader, generator)
        .map_err(|e| ActivityPubError::General(format!("JSON-LD to RDF failed: {e}")))?;

    let mut dataset = oxrdf::dataset::Dataset::new();
    for quad in &quads {
        dataset.insert(to_oxrdf_quad(quad).as_ref());
    }
    Ok(rdf_canon::canonicalize(&dataset)
        .map_err(|e| ActivityPubError::General(format!("canonicalization failed: {e}")))?)
}

fn to_oxrdf_quad(quad: &rdf_syntax::Quad<rdf_syntax::Term>) -> oxrdf::Quad {
    fn term(t: &rdf_syntax::Term) -> oxrdf::Term {
        match t {
            rdf_syntax::Term::BlankId(b) => {
                oxrdf::Term::BlankNode(oxrdf::BlankNode::new_unchecked(b.as_str()))
            }
            rdf_syntax::Term::Ground(g) => match g {
                rdf_syntax::GroundTerm::Iri(iri) => {
                    oxrdf::Term::NamedNode(oxrdf::NamedNode::new_unchecked(iri.as_str()))
                }
                rdf_syntax::GroundTerm::Literal(lit) => match &lit.r#type {
                    rdf_syntax::LiteralType::Any(iri) => {
                        oxrdf::Term::Literal(oxrdf::Literal::new_typed_literal(
                            lit.value.clone(),
                            oxrdf::NamedNode::new_unchecked(iri.as_str()),
                        ))
                    }
                    rdf_syntax::LiteralType::LangString(lang) => {
                        oxrdf::Term::Literal(oxrdf::Literal::new_language_tagged_literal_unchecked(
                            lit.value.clone(),
                            lang.as_str(),
                        ))
                    }
                },
            },
        }
    }

    let subject = match term(&quad.subject()) {
        oxrdf::Term::NamedNode(n) => oxrdf::NamedOrBlankNode::NamedNode(n),
        oxrdf::Term::BlankNode(b) => oxrdf::NamedOrBlankNode::BlankNode(b),
        oxrdf::Term::Literal(_) => unreachable!("quad subjects cannot be literals"),
    };
    let predicate = match term(&quad.predicate()) {
        oxrdf::Term::NamedNode(n) => n,
        _ => unreachable!("quad predicates cannot be blank nodes or literals"),
    };
    let object = term(&quad.object());
    let graph_name = match quad.graph() {
        Some(rdf_syntax::Term::BlankId(b)) => {
            oxrdf::GraphName::BlankNode(oxrdf::BlankNode::new_unchecked(b.as_str()))
        }
        Some(rdf_syntax::Term::Ground(rdf_syntax::GroundTerm::Iri(iri))) => {
            oxrdf::GraphName::NamedNode(oxrdf::NamedNode::new_unchecked(iri.as_str()))
        }
        _ => oxrdf::GraphName::DefaultGraph,
    };
    oxrdf::Quad::new(subject, predicate, object, graph_name)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    /// A loader with the two standard contexts pre-seeded from the
    /// shared test fixtures, so tests never hit the network.
    fn offline_loader() -> ContextLoader {
        let loader = ContextLoader::new(HttpClient::new(std::time::Duration::from_secs(10)));
        loader
            .preseed(
                "https://www.w3.org/ns/activitystreams",
                serde_json::from_str(include_str!(
                    "../../../tests/fixtures/jsonld/activitystreams.jsonld"
                ))
                .unwrap(),
            )
            .unwrap();
        loader
            .preseed(
                "https://w3id.org/security/v1",
                serde_json::from_str(include_str!(
                    "../../../tests/fixtures/jsonld/security-v1.jsonld"
                ))
                .unwrap(),
            )
            .unwrap();
        loader
    }

    /// Canonicalization of a Mastodon-shaped document — the expected
    /// N-Quads are shared with the Python SDK test suite.
    #[test]
    fn canonicalizes_a_mastodon_shaped_document() {
        let doc = json!({
            "@context": ["https://www.w3.org/ns/activitystreams", "https://w3id.org/security/v1"],
            "id": "https://example.com/activities/1",
            "type": "Create",
            "actor": "https://example.com/users/alice",
            "object": {
                "id": "https://example.com/notes/1",
                "type": "Note",
                "content": "Hello world",
                "attributedTo": "https://example.com/users/alice"
            }
        });
        let canonical = canonicalize_with(&doc, &offline_loader()).unwrap();
        let expected = "<https://example.com/activities/1> <http://www.w3.org/1999/02/22-rdf-syntax-ns#type> <https://www.w3.org/ns/activitystreams#Create> .\n\
<https://example.com/activities/1> <https://www.w3.org/ns/activitystreams#actor> <https://example.com/users/alice> .\n\
<https://example.com/activities/1> <https://www.w3.org/ns/activitystreams#object> <https://example.com/notes/1> .\n\
<https://example.com/notes/1> <http://www.w3.org/1999/02/22-rdf-syntax-ns#type> <https://www.w3.org/ns/activitystreams#Note> .\n\
<https://example.com/notes/1> <https://www.w3.org/ns/activitystreams#attributedTo> <https://example.com/users/alice> .\n\
<https://example.com/notes/1> <https://www.w3.org/ns/activitystreams#content> \"Hello world\" .";
        assert_eq!(canonical.trim_end(), expected);
    }

    /// The bundled identity context must resolve without network.
    #[test]
    fn identity_context_is_bundled() {
        let loader = ContextLoader::new(HttpClient::new(std::time::Duration::from_secs(10)));
        let iri = Iri::new("https://w3id.org/identity/v1").unwrap();
        let doc = JsonLdLoader::load(&loader, &iri).expect("bundled context must load");
        let value = json_ld::syntax::to_value(doc.document).unwrap();
        assert!(value.to_string().contains("dc:creator"));
    }
}
