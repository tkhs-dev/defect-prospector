use clap_complete::shells::Zsh;

// Regression test: a command with two multi-valued positionals, where the
// last one is `required` and `raw`, used to emit two catch-all `*::` specs in
// the zsh completion. zsh's `_arguments` rejects that with
// "doubled rest argument definition".
#[test]
fn two_multi_length_args_emit_single_catch_all() {
    let mut cmd = clap::Command::new("bug")
        .arg(
            clap::Arg::new("targets")
                .help("targets to search")
                .num_args(1..),
        )
        .arg(
            clap::Arg::new("files")
                .help("files to search for")
                .num_args(1..)
                .required(true)
                .raw(true),
        );

    let mut buf = vec![];
    clap_complete::generate(Zsh, &mut cmd, "bug", &mut buf);
    let output = String::from_utf8(buf).unwrap();

    let catch_all_specs: Vec<&str> = output
        .lines()
        .filter(|line| line.starts_with("'*"))
        .collect();

    assert_eq!(
        catch_all_specs.len(),
        1,
        "expected exactly one catch-all `*` positional spec, got: {:#?}",
        catch_all_specs
    );
    assert!(
        catch_all_specs[0].contains("targets"),
        "expected the catch-all spec to be for `targets`, got: {}",
        catch_all_specs[0]
    );
}
