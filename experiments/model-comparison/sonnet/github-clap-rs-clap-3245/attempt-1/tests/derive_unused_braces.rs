#![deny(unused_braces)]

use clap::{ArgEnum, Parser, Subcommand};

#[derive(Debug, PartialEq, ArgEnum, Clone)]
enum DisplayFormat {
    List,
}

impl Default for DisplayFormat {
    fn default() -> Self {
        DisplayFormat::List
    }
}

#[derive(Parser)]
struct Cli {
    #[clap(subcommand)]
    command: Commands,
}

#[derive(Subcommand)]
enum Commands {
    Hosts {
        #[clap(short, long, arg_enum, default_value_t)]
        format: DisplayFormat,
    },
}

#[test]
fn default_value_t_no_unused_braces() {
    let cli = Cli::try_parse_from(&["test", "hosts"]).unwrap();
    match cli.command {
        Commands::Hosts { format } => assert_eq!(format, DisplayFormat::List),
    }
}
