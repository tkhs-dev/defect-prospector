use clap::{App, AppSettings, Arg};

// Regression test: a short flag subcommand grouped with other short flags (`-Si`)
// that appears after a long option with a value (`--pm mockpm`) must still let
// the subcommand's own args (`-i`) and positionals (`docker`) be parsed correctly.
#[test]
fn flag_subcommand_short_group_after_long_arg_with_value() {
    let matches = App::new("pacaptr")
        .setting(AppSettings::SubcommandRequiredElseHelp)
        .subcommand(
            App::new("sync")
                .short_flag('S')
                .long_flag("sync")
                .arg(Arg::new("info").long("info").short('i'))
                .arg(Arg::new("package").multiple(true).takes_value(true)),
        )
        .arg(
            Arg::new("pm")
                .long("pm")
                .multiple(false)
                .takes_value(true)
                .global(true),
        )
        .get_matches_from(vec!["pacaptr", "--pm", "mockpm", "-Si", "docker"]);

    assert_eq!(matches.value_of("pm"), Some("mockpm"));
    let sync_matches = matches
        .subcommand_matches("sync")
        .expect("sync subcommand should be selected");
    assert!(sync_matches.is_present("info"));
    let packages: Vec<_> = sync_matches.values_of("package").unwrap().collect();
    assert_eq!(packages, vec!["docker"]);
}
