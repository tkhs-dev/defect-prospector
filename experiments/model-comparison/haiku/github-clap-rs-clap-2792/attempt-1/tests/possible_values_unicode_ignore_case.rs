#[test]
#[cfg(feature = "unicode")]
fn possible_values_case_insensitive_non_latin() {
    let m = clap::App::new("pv")
        .arg(
            clap::Arg::new("option")
                .short('o')
                .long("option")
                .takes_value(true)
                .possible_value("σ")
                .case_insensitive(true),
        )
        .try_get_matches_from(vec!["pv", "--option", "Σ"]);

    assert!(m.is_ok());
    assert_eq!(m.unwrap().value_of("option"), Some("Σ"));
}
