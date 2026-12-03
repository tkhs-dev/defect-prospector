fn render(cmd: clap::Command) -> String {
    let mut buf = Vec::new();
    clap_mangen::Man::new(cmd).render(&mut buf).unwrap();
    String::from_utf8(buf).unwrap()
}

#[test]
fn optional_values_render_as_optional() {
    let cmd = clap::Command::new("my-app")
        .arg(
            clap::Arg::new("config")
                .long("config")
                .value_name("FILE")
                .require_equals(true)
                .num_args(0..=1)
                .help("Optional config file"),
        )
        .arg(
            clap::Arg::new("output")
                .long("output")
                .value_name("PATH")
                .num_args(0..=1)
                .help("Optional output"),
        );
    let out = render(cmd);
    assert!(
        out.contains("\\fB\\-\\-config\\fR[=\\fI<FILE>\\fR]"),
        "unexpected output:\n{out}"
    );
    assert!(
        out.contains("\\fB\\-\\-output\\fR [\\fI<PATH>\\fR]"),
        "unexpected output:\n{out}"
    );
}
