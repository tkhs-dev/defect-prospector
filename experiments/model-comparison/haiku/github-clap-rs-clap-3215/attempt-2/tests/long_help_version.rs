use clap::App;

// Regression test: `--help` (long help) must render the short version string
// (`App::version`), not the long version string (`App::long_version`), which is
// reserved for `--version`.
#[test]
fn long_help_uses_short_version() {
    let mut app = App::new("foo")
        .version("1.0")
        .long_version("1.0 (abcdefg)");

    let mut buf = Vec::new();
    app.write_long_help(&mut buf).unwrap();
    let help = String::from_utf8(buf).unwrap();

    assert!(
        help.starts_with("foo 1.0\n"),
        "long help should begin with the short version, got:\n{}",
        help
    );
    assert!(
        !help.contains("abcdefg"),
        "long help should not include the long version, got:\n{}",
        help
    );
}
