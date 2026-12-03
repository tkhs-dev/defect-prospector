#![cfg(feature = "derive")]
#![deny(warnings)]

use clap::Clap;

#[test]
fn nested_subcommand_no_unused_braces() {
    #[derive(Clap, Debug)]
    enum Command {
        Command {
            #[clap(subcommand)]
            cmd: Option<SubCommand>,
        },
    }

    #[derive(Clap, Debug)]
    enum SubCommand {}

    assert!(Command::try_parse_from(&["test", "command"]).is_ok());
}
