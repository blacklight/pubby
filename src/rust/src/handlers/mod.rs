//! ActivityPub handlers — mirrors `pubby.handlers`.

pub mod client;
pub mod discovery;
pub mod handler;
pub mod inbox;
pub mod multi;
pub mod outbox;

pub use discovery::{NodeInfoStats, NodeInfoStatsFn};
pub use handler::{ActivityPubHandler, HandlerOptions};
pub use inbox::{
    ActivityDisposition, FollowPolicyFn, InboxOptions, InboxProcessor, OnActivityReceived,
    OnFollowResponse, OnInteractionReceived, OnQuoteRejected, OnQuoteRevoked, QuotePolicyDecision,
    QuotePolicyFn,
};
pub use multi::{ActorResolver, MultiActorHandler};
pub use outbox::{
    build_quote_revoke_activity, quote_authorization_id, DeliverFn, DeliveryOutcome,
    OnDeliveryResult, OutboxProcessor,
};
