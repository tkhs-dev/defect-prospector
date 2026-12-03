// Regression test: deriving `Clap`/`Subcommand` for an enum that holds an
// `Option<Subcommand>` must not emit an `unused_braces` warning. The crate is
// compiled with `deny(warnings)`, so the warning would make this test fail to
// build.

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
    Sub {},
}

#[test]
fn optional_subcommand_no_unused_braces_warning() {
    assert_eq!(
        Command::Command { cmd: None },
        Command::parse_from(&["test", "command"])
    );
    assert_eq!(
        Command::Command {
            cmd: Some(SubCommand::Sub {})
        },
        Command::parse_from(&["test", "command", "sub"])
    );
}
