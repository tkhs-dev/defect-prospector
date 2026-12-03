// Regression test: deriving `Clap` for a subcommand field wrapped in `Option<...>`
// used to emit an `unused_braces` warning from the generated code. With
// `deny(warnings)` any such warning becomes a compile error.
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
enum SubCommand {}

#[test]
fn multilayer_subcommand_option_no_unused_braces_warning() {
    assert_eq!(
        Command::Command { cmd: None },
        Command::parse_from(&["test", "command"])
    );
}
