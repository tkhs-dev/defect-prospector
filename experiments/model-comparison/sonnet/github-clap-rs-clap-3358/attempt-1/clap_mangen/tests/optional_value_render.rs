use clap::{Arg, ArgAction, Command};

#[test]
fn optional_value_rendered_with_brackets() {
    let cmd = Command::new("my-app").arg(
        Arg::new("cfg")
            .long("config")
            .num_args(0..=1)
            .require_equals(true)
            .action(ArgAction::Set)
            .value_name("FILE"),
    );
    let mut buf = Vec::new();
    clap_mangen::Man::new(cmd).render(&mut buf).unwrap();
    let out = String::from_utf8(buf).unwrap();
    assert!(out.contains("[=\\fI<FILE>\\fR]"), "{}", out);
}
