#![cfg(feature = "derive")]
#![deny(unused_braces)]

use clap::{ArgEnum, Parser, Subcommand};

#[derive(Debug, ArgEnum, Clone, PartialEq)]
enum DisplayFormat {
    List,
}

impl Default for DisplayFormat {
    fn default() -> Self {
        DisplayFormat::List
    }
}

#[derive(Parser, Debug, PartialEq)]
struct Cli {
    #[clap(subcommand)]
    command: Commands,
}

#[derive(Subcommand, Debug, PartialEq)]
enum Commands {
    Hosts {
        #[clap(short, long, arg_enum, default_value_t)]
        format: DisplayFormat,
    },
}

#[test]
fn subcommand_arg_enum_default_value_t_does_not_warn_unused_braces() {
    assert_eq!(
        Cli {
            command: Commands::Hosts {
                format: DisplayFormat::List
            }
        },
        Cli::try_parse_from(&["test", "hosts"]).unwrap()
    );
}
