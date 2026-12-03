use clap::{App, Arg};

// `-cu` where `-c` takes an optional, `require_equals` value (min_values(0))
// must not treat the attached `u` as the value of `-c`; `u` must be parsed
// as the next short flag.
#[test]
fn min_values_zero_require_equals_combined_short_flags() {
    let res = App::new("foo")
        .arg(
            Arg::new("check")
                .short('c')
                .long("check")
                .takes_value(true)
                .require_equals(true)
                .min_values(0)
                .possible_values(&["silent", "quiet", "diagnose-first"]),
        )
        .arg(Arg::new("unique").short('u').long("unique"))
        .try_get_matches_from(vec!["foo", "-cu"]);

    let m = res.expect("`-cu` should parse without a missing-value error");
    assert!(m.is_present("check"));
    assert!(m.is_present("unique"));
    assert_eq!(m.value_of("check"), None);
}
