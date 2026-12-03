use clap::{Arg, ArgAction, Command};

#[test]
fn zsh_two_multi_valued_with_last_emits_single_catch_all() {
    let mut cmd = Command::new("bug")
        .arg(Arg::new("targets").num_args(1..).action(ArgAction::Append))
        .arg(
            Arg::new("files")
                .num_args(1..)
                .action(ArgAction::Append)
                .required(true)
                .last(true),
        );
    let mut buf = Vec::new();
    clap_complete::generate(clap_complete::shells::Zsh, &mut cmd, "bug", &mut buf);
    let out = String::from_utf8(buf).unwrap();
    let count = out.matches("'*:").count();
    assert_eq!(count, 1, "zsh rejects doubled rest arguments:\n{}", out);
}
