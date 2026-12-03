// Regression test for https://github.com/clap-rs/clap/issues/2712
//
// Deriving `Clap` on an enum with a variant holding an optional nested
// subcommand must not emit `unused_braces` warnings.

#![deny(warnings)]

use clap::Clap;

#[derive(Clap, Debug, PartialEq)]
enum Command {
    Command {
        #[clap(subcommand)]
        cmd: Option<SubCommand>,
    },
}

#[derive(Clap, Debug, PartialEq)]
enum SubCommand {
    Sub,
}

#[test]
fn no_unused_braces_warning_for_optional_nested_subcommand() {
    assert_eq!(
        Command::Command { cmd: None },
        Command::parse_from(&["test", "command"])
    );
    assert_eq!(
        Command::Command {
            cmd: Some(SubCommand::Sub)
        },
        Command::parse_from(&["test", "command", "sub"])
    );
}
