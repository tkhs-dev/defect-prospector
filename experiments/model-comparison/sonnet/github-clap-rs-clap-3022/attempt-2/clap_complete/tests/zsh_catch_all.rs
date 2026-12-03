#[test]
fn zsh_emits_single_catch_all_for_two_multi_valued_positionals() {
    let mut cmd = clap::Command::new("bug")
        .arg(clap::Arg::new("targets").num_args(1..))
        .arg(
            clap::Arg::new("files")
                .num_args(1..)
                .required(true)
                .last(true),
        );
    let mut buf = Vec::new();
    clap_complete::generate(clap_complete::shells::Zsh, &mut cmd, "bug", &mut buf);
    let out = String::from_utf8(buf).unwrap();
    let count = out.matches("'*::").count();
    assert_eq!(count, 1, "zsh rejects doubled rest arguments:\n{}", out);
}
