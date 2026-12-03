use clap::{App, AppSettings, Arg};

// A short flag subcommand (`-S`) grouped with another short flag (`-i`) that
// appears *after* a long argument must still parse the remaining short flags
// and leave the trailing positional values to the subcommand.
#[test]
fn flag_subcommand_short_group_after_long_arg() {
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

    assert_eq!(Some("mockpm"), matches.value_of("pm"));
    let sync_matches = matches
        .subcommand_matches("sync")
        .expect("sync subcommand should be selected");
    assert!(sync_matches.is_present("info"));
    let packages: Vec<_> = sync_matches.values_of("package").unwrap().collect();
    assert_eq!(packages, vec!["docker"]);
}
