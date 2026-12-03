use clap::{Arg, ArgAction, Command};

fn generate_zsh(mut cmd: Command, name: &str) -> String {
    let mut buf = vec![];
    clap_complete::generate(clap_complete::shells::Zsh, &mut cmd, name, &mut buf);
    String::from_utf8(buf).unwrap()
}

#[test]
fn two_multi_valued_positionals_emit_single_catch_all() {
    let name = "my-app";
    let cmd = Command::new(name)
        .arg(Arg::new("targets").action(ArgAction::Append).num_args(1..))
        .arg(
            Arg::new("files")
                .action(ArgAction::Append)
                .num_args(1..)
                .required(true)
                .last(true),
        );

    let out = generate_zsh(cmd, name);

    let catch_alls: Vec<&str> = out
        .lines()
        .filter(|l| l.trim_start().starts_with("'*::"))
        .collect();
    assert_eq!(
        catch_alls.len(),
        1,
        "zsh rejects doubled rest argument definitions; got:\n{}",
        out
    );
    assert!(catch_alls[0].starts_with("'*::targets"), "{}", out);
    assert!(!out.contains("'*::files"), "{}", out);
}
