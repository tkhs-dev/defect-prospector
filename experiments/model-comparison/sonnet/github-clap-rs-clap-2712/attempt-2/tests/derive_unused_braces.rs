#![deny(warnings)]
#![cfg(feature = "derive")]

use clap::{Clap, IntoApp};

#[derive(Clap, Debug)]
enum Command {
    Command {
        #[clap(subcommand)]
        cmd: Option<SubCommand>,
    },
}

#[derive(Clap, Debug)]
enum SubCommand {}

#[test]
fn no_unused_braces_warning_for_nested_subcommand() {
    let _ = Command::into_app();
}
