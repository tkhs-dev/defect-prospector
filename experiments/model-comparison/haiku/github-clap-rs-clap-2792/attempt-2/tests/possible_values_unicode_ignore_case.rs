#[test]
#[cfg(feature = "unicode")]
fn possible_values_case_insensitive_multiple_non_ascii() {
    let m = clap::App::new("pv")
        .arg(
            clap::Arg::new("option")
                .short('o')
                .long("option")
                .takes_value(true)
                .possible_values(["ÄÖÜ", "plain"])
                .case_insensitive(true),
        )
        .try_get_matches_from(vec!["pv", "--option", "äöü"]);

    assert!(m.is_ok(), "{:?}", m.err());
    assert!(m.unwrap().value_of("option").is_some());
}
