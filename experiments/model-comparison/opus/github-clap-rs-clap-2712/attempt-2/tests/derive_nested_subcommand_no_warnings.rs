#![cfg(feature = "derive")]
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
fn optional_nested_subcommand_has_no_unused_braces_warning() {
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
