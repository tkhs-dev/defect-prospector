use clap::{App, Arg};

// Regression test: with `require_equals(true)` and `min_values(0)`, a short
// option that does not receive `=value` must not swallow the remaining
// characters of a combined short flag group (`-cuv`). The remaining flags
// must still be parsed as flags.
#[test]
fn short_require_equals_min_values_zero_does_not_consume_combined_flags() {
    let m = App::new("foo")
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
        .arg(Arg::new("verbose").short('v').long("verbose"))
        .get_matches_from(&["foo", "-cuv"]);
    assert!(m.is_present("check"));
    assert!(m.is_present("unique"));
    assert!(m.is_present("verbose"));
    assert_eq!(m.value_of("check"), None);
}
