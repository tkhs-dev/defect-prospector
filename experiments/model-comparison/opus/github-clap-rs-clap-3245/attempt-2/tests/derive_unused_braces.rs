#![cfg(feature = "derive")]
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
fn default_value_t_no_unused_braces_in_subcommand() {
    assert_eq!(
        Cli::try_parse_from(&["test", "hosts"]).unwrap(),
        Cli {
            command: Commands::Hosts {
                format: DisplayFormat::List
            }
        }
    );
}

#[test]
fn default_value_t_no_unused_braces_in_struct() {
    assert_eq!(
        Flat::try_parse_from(&["test", "--format", "table"]).unwrap(),
        Flat {
            format: DisplayFormat::Table
        }
    );
    assert_eq!(
        Flat::try_parse_from(&["test"]).unwrap(),
        Flat {
            format: DisplayFormat::List
        }
    );
}
