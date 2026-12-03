#![cfg(feature = "unicode")]

use clap::{App, Arg, ArgValue};

#[test]
fn arg_value_ignore_case_non_ascii() {
    let m = App::new("pv")
        .arg(
            Arg::new("option")
                .long("option")
                .takes_value(true)
                .possible_value(ArgValue::new("x").alias("é"))
                .case_insensitive(true),
        )
        .try_get_matches_from(vec!["pv", "--option", "É"]);
    assert!(m.is_ok(), "{:?}", m.err());
}
