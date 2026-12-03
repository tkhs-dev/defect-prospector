#[test]
fn optional_values_render_as_optional() {
    let cmd = clap::Command::new("my-app")
        .arg(
            clap::Arg::new("color")
                .long("color")
                .value_name("WHEN")
                .num_args(0..=1)
                .require_equals(true)
                .help("Colorize output"),
        )
        .arg(
            clap::Arg::new("config")
                .long("config")
                .value_name("FILE")
                .num_args(0..=1)
                .help("Optional config file"),
        );

    let mut buf = vec![];
    clap_mangen::Man::new(cmd).render(&mut buf).unwrap();
    let out = String::from_utf8(buf).unwrap();

    assert!(
        out.contains(r"\fB\-\-color\fR[=\fI<WHEN>\fR]"),
        "optional value with require_equals should render as `[=<WHEN>]`:\n{out}"
    );
    assert!(
        out.contains(r"\fB\-\-config\fR [\fI<FILE>\fR]"),
        "optional value should render as `[<FILE>]`:\n{out}"
    );
}
