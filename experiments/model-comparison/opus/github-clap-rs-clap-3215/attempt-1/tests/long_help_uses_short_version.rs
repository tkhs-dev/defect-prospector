use clap::App;

#[test]
fn long_help_uses_short_version_not_long_version() {
    let mut app = App::new("foo")
        .version("1.0")
        .long_version("1.0\n+native-tls")
        .about("Simple program");

    let mut buf = Vec::new();
    app.write_long_help(&mut buf).unwrap();
    let help = String::from_utf8(buf).unwrap();

    assert!(
        help.starts_with("foo 1.0\nSimple program\n"),
        "unexpected help output:\n{}",
        help
    );
    assert!(
        !help.contains("+native-tls"),
        "long help should not include long_version:\n{}",
        help
    );
}
