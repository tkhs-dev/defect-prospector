use clap::{App, Arg, ArgSettings};

#[test]
fn require_equals_min_values_zero_combined_short_flags() {
    let res = App::new("prog")
        .arg(
            Arg::new("check")
                .short('c')
                .long("check")
                .setting(ArgSettings::TakesValue)
                .setting(ArgSettings::RequireEquals)
                .min_values(0)
                .possible_values(&["silent", "quiet", "diagnose-first"]),
        )
        .arg(Arg::new("unique").short('u').long("unique"))
        .try_get_matches_from(vec!["prog", "-cu"]);
    assert!(res.is_ok(), "{:?}", res.unwrap_err());
    let m = res.unwrap();
    assert!(m.is_present("check"));
    assert!(m.is_present("unique"));
}
