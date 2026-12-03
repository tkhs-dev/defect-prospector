#[test]
fn single_variadic_value_renders_ellipsis() {
    // A single value name with an unbounded number of values renders as
    // `<FILE>...` rather than `=<FILE>`.
    let cmd = clap::Command::new("my-app").arg(
        clap::Arg::new("files")
            .long("files")
            .value_name("FILE")
            .num_args(1..)
            .help("Input files"),
    );

    let mut buf = vec![];
    clap_mangen::Man::new(cmd).render(&mut buf).unwrap();
    let rendered = String::from_utf8(buf).unwrap();

    assert!(
        rendered.contains("\\fB\\-\\-files\\fR \\fI<FILE>...\\fR"),
        "unexpected rendering:\n{rendered}"
    );
}
