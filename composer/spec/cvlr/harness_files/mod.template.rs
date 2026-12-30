//! Certora verification harness.
//!
//! Compiled only under the `certora` feature, which `lib.rs` gates this module on.

// Links `cvlr` even when no rule uses it, so a build that declares no rules still carries the
// `.cvlr_rules` section that says so.
extern crate cvlr as _;

pub mod specs;
