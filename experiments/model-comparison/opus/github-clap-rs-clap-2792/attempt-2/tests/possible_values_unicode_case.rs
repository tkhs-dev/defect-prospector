use clap::{App, Arg};

#[test]
fn case_insensitive_unicode_possible_value() {
    let m = App::new("pv")
        .arg(
            Arg::new("option")
                .short('o')
                .long("--option")
                .takes_value(true)
                .possible_value("ä")
                .case_insensitive(true),
        )
        .try_get_matches_from(vec!["pv", "--option", "Ä"]);

    assert!(m.is_ok(), "{:?}", m.unwrap_err());
    assert_eq!(m.unwrap().value_of("option"), Some("Ä"));
}
