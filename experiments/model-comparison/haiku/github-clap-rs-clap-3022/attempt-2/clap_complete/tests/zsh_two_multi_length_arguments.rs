use clap::{Arg, Command};
use clap_complete::{generate, shells::Zsh};

// Regression test: a command with two multi-length positional arguments, where
// the second is `raw(true)` (i.e. `program <targets>... -- <files>...`), used to
// emit two catch-all `*::` specs in the zsh completion, which made zsh's
// `_arguments` fail with "doubled rest argument definition".
#[test]
fn zsh_two_multi_length_arguments_emits_single_catch_all() {
    let name = "bug";
    let mut cmd = Command::new(name)
        .arg(
            Arg::new("targets")
                .help("Targets to operate on")
                .num_args(1..),
        )
        .arg(
            Arg::new("files")
                .help("Files to search for")
                .required(true)
                .raw(true),
        );

    let mut buf = vec![];
    generate(Zsh, &mut cmd, name, &mut buf);
    let output = String::from_utf8(buf).expect("zsh completion is valid UTF-8");

    let catch_all_count = output.matches("'*::").count();
    assert_eq!(
        catch_all_count, 1,
        "expected exactly one catch-all `*::` positional spec, found {catch_all_count}:\n{output}"
    );
}
