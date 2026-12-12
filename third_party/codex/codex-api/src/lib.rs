pub(crate) mod auth;
pub(crate) mod error;
pub(crate) mod rate_limits;

/// Path of the Responses endpoint, relative to a provider's base URL.
pub const RESPONSES_PATH: &str = "/responses";


pub use crate::auth::AuthError;
pub use crate::auth::AuthProvider;
