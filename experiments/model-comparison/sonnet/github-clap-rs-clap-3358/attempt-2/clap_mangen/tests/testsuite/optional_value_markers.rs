fn render(cmd: clap::Command) -> String {
    let mut buf = vec![];
    clap_mangen::Man::new(cmd).render(&mut buf).unwrap();
    String::from_utf8(buf).unwrap()
}

#[test]
fn optional_value_rendered_with_brackets() {
    let cmd = clap::Command::new("my-app").arg(
        clap::Arg::new("config")
            .long("config")
            .value_name("FILE")
            .require_equals(true)
            .num_args(0..=1),
    );
    let out = render(cmd);
    assert!(
        out.contains("\\fB\\-\\-config\\fR[=\\fI<FILE>\\fR]"),
        "{out}"
    );
}
