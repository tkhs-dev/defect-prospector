//! Regression test: `default_value_t` must not trigger `unused_braces` warnings
//! in derive-generated code.

#![deny(warnings)]

use clap::{ArgEnum, Parser, Subcommand};

#[derive(Debug, ArgEnum, Clone, PartialEq)]
enum DisplayFormat {
    List,
    Table,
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

#[derive(Parser, Debug, PartialEq)]
struct Flat {
    #[clap(short, long, arg_enum, default_value_t)]
    format: DisplayFormat,
}

#[test]
fn default_value_t_arg_enum_no_unused_braces() {
    assert_eq!(
        Cli {
            command: Commands::Hosts {
                format: DisplayFormat::List
            }
        },
        Cli::try_parse_from(&["test", "hosts"]).unwrap()
    );
    assert_eq!(
        Flat {
            format: DisplayFormat::Table
        },
        Flat::try_parse_from(&["test", "--format", "table"]).unwrap()
    );
    assert_eq!(
        Flat {
            format: DisplayFormat::List
        },
        Flat::try_parse_from(&["test"]).unwrap()
    );
}
