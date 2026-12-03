use clap::{App, ErrorKind};

#[test]
fn long_help_uses_short_version_not_long_version() {
    let res = App::new("foo")
        .version("3.0")
        .long_version("3.0 (abcdefg)")
        .try_get_matches_from(vec!["foo", "--help"]);

    assert!(res.is_err());
    let err = res.unwrap_err();
    assert_eq!(err.kind, ErrorKind::DisplayHelp);

    let help = err.to_string();
    assert!(help.starts_with("foo 3.0\n"), "{}", help);
    assert!(!help.contains("abcdefg"), "{}", help);
}
