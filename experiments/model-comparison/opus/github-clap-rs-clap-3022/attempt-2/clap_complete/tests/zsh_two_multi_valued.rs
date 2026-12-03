#[test]
fn zsh_two_multi_valued_arguments_no_doubled_rest() {
    let cmd = clap::Command::new("my-app")
        .arg(clap::Arg::new("first").num_args(1..))
        .arg(clap::Arg::new("second").num_args(1..).last(true));

    let mut cmd = cmd;
    let mut buf = Vec::new();
    clap_complete::generate(clap_complete::shells::Zsh, &mut cmd, "my-app", &mut buf);
    let out = String::from_utf8(buf).unwrap();

    let rest_defs = out
        .lines()
        .filter(|l| l.trim_start().starts_with("'*:"))
        .count();
    assert_eq!(
        rest_defs, 1,
        "expected exactly one catch-all rest argument definition, got:\n{out}"
    );
    assert!(out.contains("'*::first"), "{out}");
    assert!(!out.contains("::second"), "{out}");
}
